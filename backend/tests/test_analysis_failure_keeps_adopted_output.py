"""A failed analysis never drops an output table another actor registered, and only the worker registers one."""

import asyncio
import re
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

import app.core.db as core_db
from app.modules.catalog.datasets.domain.models import Dataset
from app.platform.jobs.models import IngestJob
import app.processing.analysis.tasks as analysis_tasks
from app.processing.analysis.tasks import (
    _complete_job_for_attempt,
    _materialize,
    analysis_output_table_name,
    drop_unadopted_analysis_output,
    recorded_analysis_output_tables,
)
from app.platform.jobs.heartbeat import ANALYSIS_OUTPUT_NAME_PATTERN
from app.processing.ingest.schemas import (
    ANALYSIS_OUTPUT_TABLE_CODE,
    RegisterRequest,
    RegistrationRefusal,
)

from tests.factories import get_user_id
from tests.test_analysis_preview import _create_polygon_dataset


async def _create_job(session: AsyncSession, user_id: uuid.UUID) -> IngestJob:
    job = IngestJob(
        source_filename="analysis-test", created_by=user_id, status="pending"
    )
    session.add(job)
    await session.commit()
    await session.refresh(job)
    return job


async def _table_exists(_session: AsyncSession, table: str) -> bool:
    """Read on a fresh connection: the caller's open transaction can miss a DROP."""
    async with core_db.async_session() as fresh:
        return (
            await fresh.execute(
                text("SELECT to_regclass(:ref)").bindparams(ref=f'data."{table}"')
            )
        ).scalar_one() is not None


async def _output_table(session: AsyncSession, job: IngestJob) -> str:
    """A committed, unregistered output table carrying this job's scope."""
    table = analysis_output_table_name(
        f"out_{uuid.uuid4().hex[:6]}", job.id, job.attempt_id
    )
    await session.execute(
        text(f'CREATE TABLE data."{table}" (gid SERIAL PRIMARY KEY, name TEXT)')
    )
    await session.execute(text(f"INSERT INTO data.\"{table}\" (name) VALUES ('a')"))
    await session.commit()
    return table


async def _lock_waiters(session: AsyncSession, table: str) -> int:
    waiting = (
        await session.execute(
            text(
                "SELECT count(*) FROM pg_locks"
                " WHERE relation = to_regclass(:ref) AND NOT granted"
            ).bindparams(ref=f'data."{table}"')
        )
    ).scalar_one()
    await session.rollback()
    return waiting


@pytest.fixture
def _operator_may_register_an_output_name():
    """Admit an operator's registration of an analysis output's name, as earlier releases did."""
    with patch(
        "app.processing.ingest.service.recorded_analysis_output",
        AsyncMock(return_value=False),
    ):
        yield


async def _fail_after_an_operator_registers(
    session: AsyncSession,
) -> tuple[IngestJob, str, Dataset]:
    """Run an analysis whose output an operator registers before the worker does."""
    import app.processing.ingest.service as ingest_service

    admin_id = await get_user_id(session, "admin")
    ds = await _create_polygon_dataset(session, created_by=admin_id)
    job = await _create_job(session, admin_id)
    real_register = ingest_service.register_existing_table
    out_tables: list[str] = []

    async def operator_registers_first(worker, request, user, **kwargs):
        out_tables.append(request.table_name)
        async with core_db.async_session() as operator:
            await real_register(
                operator,
                RegisterRequest(table_name=request.table_name, title="Adopted"),
                SimpleNamespace(id=admin_id),
            )
            await operator.commit()
        # The worker's own registration now meets the duplicate check.
        return await real_register(worker, request, user, **kwargs)

    with patch.object(
        ingest_service, "register_existing_table", operator_registers_first
    ):
        await _materialize(
            job_id=str(job.id),
            dataset_id=str(ds.id),
            user_id=str(admin_id),
            operation="centroid",
            title=f"Adopted {uuid.uuid4().hex[:6]}",
        )

    await session.refresh(job)
    assert job.status == "failed"
    assert out_tables, "materialize never reached registration"
    adopted = (
        await session.execute(
            select(Dataset).where(Dataset.table_name == out_tables[0])
        )
    ).scalar_one_or_none()
    assert adopted is not None
    return job, out_tables[0], adopted


@pytest.mark.parametrize(("base", "suffix"), [("parcels", None), ("p" * 63, 20)])
def test_an_output_name_carries_its_job_where_registration_looks(base, suffix):
    job_uuid, attempt_uuid = uuid.uuid4(), uuid.uuid4()
    name = analysis_output_table_name(
        base, job_uuid, attempt_uuid, collision_suffix=suffix
    )

    found = re.search(ANALYSIS_OUTPUT_NAME_PATTERN, name)

    assert found is not None
    assert found.group(1) == str(job_uuid)[:8]


async def test_an_operator_registration_before_the_worker_is_refused(
    test_db_session: AsyncSession,
):
    """The run registers its own output and completes."""
    import app.processing.ingest.service as ingest_service

    session = test_db_session
    admin_id = await get_user_id(session, "admin")
    ds = await _create_polygon_dataset(session, created_by=admin_id)
    job = await _create_job(session, admin_id)
    real_register = ingest_service.register_existing_table
    refusals: list[str] = []

    async def operator_registers_first(worker, request, user, **kwargs):
        async with core_db.async_session() as operator:
            try:
                await real_register(
                    operator,
                    RegisterRequest(table_name=request.table_name, title="Adopted"),
                    SimpleNamespace(id=admin_id),
                )
            except RegistrationRefusal as exc:
                refusals.append(exc.code)
            await operator.commit()
        return await real_register(worker, request, user, **kwargs)

    with patch.object(
        ingest_service, "register_existing_table", operator_registers_first
    ):
        await _materialize(
            job_id=str(job.id),
            dataset_id=str(ds.id),
            user_id=str(admin_id),
            operation="centroid",
            title=f"Output {uuid.uuid4().hex[:6]}",
        )

    await session.refresh(job)
    assert refusals == [ANALYSIS_OUTPUT_TABLE_CODE]
    assert job.status == "complete"
    output = await session.get(Dataset, job.dataset_id)
    assert output.origin_ref["managed"] is True
    assert await _table_exists(session, output.table_name)


@pytest.mark.usefixtures("_operator_may_register_an_output_name")
class TestFailedAnalysisKeepsAnAdoptedOutput:
    async def test_an_operator_registration_before_the_worker_keeps_the_table(
        self, test_db_session: AsyncSession
    ):
        _job, table, _adopted = await _fail_after_an_operator_registers(test_db_session)

        assert await _table_exists(test_db_session, table), (
            "the failed job dropped a table an operator had registered"
        )

    async def test_a_detached_output_survives_the_sweep(
        self, test_db_session: AsyncSession
    ):
        from app.modules.catalog.datasets.domain.service import delete_dataset

        job, table, adopted = await _fail_after_an_operator_registers(test_db_session)
        assert table in recorded_analysis_output_tables(job.user_metadata)

        # The operator deletes the dataset; GeoLens does not own the table, so
        # the delete detaches it and leaves it standing.
        with patch("app.platform.storage.provider.get_storage"):
            await delete_dataset(test_db_session, adopted.id, "Adopted")
        await test_db_session.commit()
        assert await _table_exists(test_db_session, table)

        async with core_db.async_session() as sweep:
            outcome = await drop_unadopted_analysis_output(
                sweep,
                out_table=table,
                schema="data",
                job_id=str(job.id),
                owner_job_uuid=job.id,
            )

        assert outcome == "adopted"
        assert await _table_exists(test_db_session, table), (
            "the sweep dropped a table the operator detached and kept"
        )

    async def test_a_locked_catalog_fails_the_cleanup_within_its_bound(
        self, test_db_session: AsyncSession, monkeypatch
    ):
        monkeypatch.setattr(analysis_tasks, "CLEANUP_LOCK_TIMEOUT", "200ms")
        admin_id = await get_user_id(test_db_session, "admin")
        job = await _create_job(test_db_session, admin_id)
        table = await _output_table(test_db_session, job)

        async with core_db.async_session() as migration:
            await migration.execute(
                text("LOCK TABLE catalog.datasets IN ACCESS EXCLUSIVE MODE")
            )
            try:
                async with core_db.async_session() as reaper:
                    outcome = await asyncio.wait_for(
                        drop_unadopted_analysis_output(
                            reaper,
                            out_table=table,
                            schema="data",
                            job_id=str(job.id),
                            owner_job_uuid=job.id,
                        ),
                        timeout=15,
                    )
            finally:
                await migration.rollback()

        assert outcome == "failed"
        assert outcome not in analysis_tasks.ANALYSIS_OUTPUT_FINAL_OUTCOMES
        assert await _table_exists(test_db_session, table)

    @pytest.mark.parametrize("cleanup", ["sweep", "stale_completion"])
    async def test_a_registration_in_flight_is_waited_for(
        self, test_db_session: AsyncSession, cleanup
    ):
        """The drop waits on the registration's lock, then sees its dataset row."""
        import app.processing.ingest.service as ingest_service

        admin_id = await get_user_id(test_db_session, "admin")
        job = await _create_job(test_db_session, admin_id)
        table = await _output_table(test_db_session, job)

        async with core_db.async_session() as operator:
            await ingest_service.register_existing_table(
                operator,
                RegisterRequest(table_name=table, title="In flight"),
                SimpleNamespace(id=admin_id),
            )
            async with core_db.async_session() as reaper:
                if cleanup == "sweep":
                    work = drop_unadopted_analysis_output(
                        reaper,
                        out_table=table,
                        schema="data",
                        job_id=str(job.id),
                        owner_job_uuid=job.id,
                    )
                else:
                    # The job is not running under this attempt, so the
                    # completing write loses its fence.
                    work = _complete_job_for_attempt(
                        reaper,
                        job_id=str(job.id),
                        attempt_id=job.attempt_id,
                        dataset_id=uuid.uuid4(),
                        schema="data",
                        out_table=table,
                        operation="buffer",
                    )
                drop = asyncio.create_task(work)
                # Commit only once the cleanup is queued on the table's lock.
                for _ in range(200):
                    if await _lock_waiters(test_db_session, table) or drop.done():
                        break
                    # test-wait: poll interval until the cleanup is queued on the table's lock
                    await asyncio.sleep(0.05)
                await operator.commit()
                await asyncio.wait_for(drop, timeout=30)

        assert await _table_exists(test_db_session, table), (
            "the cleanup dropped a table whose registration it waited for"
        )

    async def test_a_repeatable_read_default_still_sees_the_registration(
        self, test_db_session: AsyncSession
    ):
        import app.processing.ingest.service as ingest_service
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
        from sqlalchemy.pool import NullPool

        from app.core.config import settings

        admin_id = await get_user_id(test_db_session, "admin")
        job = await _create_job(test_db_session, admin_id)
        table = await _output_table(test_db_session, job)
        engine = create_async_engine(
            core_db.engine.url,
            poolclass=NullPool,
            connect_args={
                **settings.database_connect_args,
                "server_settings": {"default_transaction_isolation": "repeatable read"},
            },
        )
        try:
            async with core_db.async_session() as operator:
                await ingest_service.register_existing_table(
                    operator,
                    RegisterRequest(table_name=table, title="In flight"),
                    SimpleNamespace(id=admin_id),
                )
                async with async_sessionmaker(engine)() as reaper:
                    drop = asyncio.create_task(
                        drop_unadopted_analysis_output(
                            reaper,
                            out_table=table,
                            schema="data",
                            job_id=str(job.id),
                            owner_job_uuid=job.id,
                        )
                    )
                    for _ in range(200):
                        if await _lock_waiters(test_db_session, table) or drop.done():
                            break
                        # test-wait: poll interval until the cleanup is queued on the table's lock
                        await asyncio.sleep(0.05)
                    await operator.commit()
                    outcome = await asyncio.wait_for(drop, timeout=30)
        finally:
            await engine.dispose()

        assert outcome == "adopted"
        assert await _table_exists(test_db_session, table)

    async def test_a_reader_holding_the_table_leaves_it_for_the_next_sweep(
        self, test_db_session: AsyncSession, monkeypatch
    ):
        monkeypatch.setattr(analysis_tasks, "CLEANUP_LOCK_TIMEOUT", "200ms")
        admin_id = await get_user_id(test_db_session, "admin")
        job = await _create_job(test_db_session, admin_id)
        table = await _output_table(test_db_session, job)

        async with core_db.async_session() as reader:
            await reader.execute(text(f'SELECT 1 FROM data."{table}"'))
            async with core_db.async_session() as reaper:
                outcome = await asyncio.wait_for(
                    drop_unadopted_analysis_output(
                        reaper,
                        out_table=table,
                        schema="data",
                        job_id=str(job.id),
                        owner_job_uuid=job.id,
                    ),
                    timeout=15,
                )
            await reader.rollback()

        assert outcome == "failed"
        assert outcome not in analysis_tasks.ANALYSIS_OUTPUT_FINAL_OUTCOMES
        assert await _table_exists(test_db_session, table)


class _RecordingSession:
    """Answers the cleanup's probes and records every statement it is sent."""

    def __init__(self, *, exists: bool, in_transaction: bool = False) -> None:
        self.exists = exists
        self.open = in_transaction
        self.statements: list = []

    def in_transaction(self) -> bool:
        return self.open

    async def connection(self, **_kwargs) -> None:
        pass

    async def execute(self, statement, *_args, **_kwargs):
        self.statements.append(statement)
        return SimpleNamespace(first=lambda: None)

    async def scalar(self, statement):
        self.statements.append(statement)
        return self.exists

    async def commit(self) -> None:
        pass

    async def rollback(self) -> None:
        pass


def _owned_name() -> tuple[str, uuid.UUID]:
    job_uuid = uuid.uuid4()
    return analysis_output_table_name("parcels", job_uuid, uuid.uuid4()), job_uuid


async def test_a_missing_output_is_settled_without_a_drop():
    table, job_uuid = _owned_name()
    session = _RecordingSession(exists=False)

    outcome = await drop_unadopted_analysis_output(
        session, out_table=table, schema="data", job_id="j", owner_job_uuid=job_uuid
    )

    assert outcome in analysis_tasks.ANALYSIS_OUTPUT_FINAL_OUTCOMES
    sent = " ".join(str(stmt) for stmt in session.statements)
    assert "DROP" not in sent and "LOCK" not in sent


async def test_a_tenant_schema_reaches_the_hook_through_a_schema_bind():
    """Each statement names the schema in its SQL or in a bind the tenant hook routes."""
    from app.core.db.tenant_session import _SCHEMA_BIND_NAMES

    schema = "data_t_0123456789abcdef"
    table, job_uuid = _owned_name()
    session = _RecordingSession(exists=True)

    await drop_unadopted_analysis_output(
        session, out_table=table, schema=schema, job_id="j", owner_job_uuid=job_uuid
    )

    misrouted = [
        name
        for stmt in session.statements
        for name, bind in getattr(stmt, "_bindparams", {}).items()
        if isinstance(bind.value, str)
        and schema in bind.value
        and name not in _SCHEMA_BIND_NAMES
    ]
    assert not misrouted, f"{misrouted} carry the tenant schema past the hook"


async def test_a_session_already_in_a_transaction_is_left_for_a_retry():
    """An open transaction keeps its isolation level, so the cleanup refuses it."""
    table, job_uuid = _owned_name()
    session = _RecordingSession(exists=True, in_transaction=True)

    outcome = await drop_unadopted_analysis_output(
        session, out_table=table, schema="data", job_id="j", owner_job_uuid=job_uuid
    )

    assert outcome == "failed"
    assert outcome not in analysis_tasks.ANALYSIS_OUTPUT_FINAL_OUTCOMES
    assert session.statements == []


async def test_multi_tenant_without_a_tenant_is_left_for_a_retry():
    """No tenant context means the adoption is unknown, which is not final."""
    table, job_uuid = _owned_name()
    session = _RecordingSession(exists=True)

    token = analysis_tasks.current_tenant_var.set(None)
    try:
        with patch.object(analysis_tasks, "is_multi_tenant", return_value=True):
            outcome = await drop_unadopted_analysis_output(
                session,
                out_table=table,
                schema="data",
                job_id="j",
                owner_job_uuid=job_uuid,
            )
    finally:
        analysis_tasks.current_tenant_var.reset(token)

    assert outcome == "failed"
    assert not any("DROP" in str(stmt) for stmt in session.statements)
