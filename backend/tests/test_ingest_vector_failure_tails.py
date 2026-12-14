"""The two exits a vector import takes when it does not succeed.

Both are copied across tasks. The upload-safety validation exit is pasted into
four ingest tasks, so a "NO unlink" rule that reached only the two raster ones
would let a worker-side validation failure on a local-storage install delete
the user's only copy of the file it had just recorded as failed. The terminal
failure write is pasted into four tasks as well, and the shared helper the
re-upload doors use is the one that emits ``ingest_failed`` — so an operator
who had switched failure mail on would hear about raster imports and
re-uploads and hear nothing when a vector file import, a service import or a
VRT build failed.

Both are asserted by driving the real task, not by reading the source.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
import structlog.testing
from sqlalchemy import delete, select, update

from app.modules.auth.models import User
from app.platform.jobs.models import ARCHIVE_PENDING_METADATA_KEY, IngestJob
from app.processing.ingest.ogr import IngestionError
from app.processing.ingest.tasks_vector import ingest_file

pytestmark = pytest.mark.anyio


@pytest.fixture(autouse=True)
def _embedding_defers(monkeypatch) -> None:
    """The embedding defer lands, as it does with the task queue open."""

    async def _deferred(dataset) -> bool:
        return True

    monkeypatch.setattr("app.processing.embeddings.helpers.defer_embedding", _deferred)


_GEOJSON = (
    b'{"type":"FeatureCollection","features":['
    b'{"type":"Feature","properties":{"name":"a"},'
    b'"geometry":{"type":"Point","coordinates":[1.0,2.0]}}]}'
)


async def _admin_id(session) -> uuid.UUID:
    return (
        await session.execute(select(User.id).where(User.username == "admin"))
    ).scalar_one()


async def _queue_upload(session, *, file_path: str, user_id: uuid.UUID) -> IngestJob:
    """A pending file-import job bound to a LOCAL staging path.

    ``file_path == original_file_path`` is the shape that matters here: on a
    local-storage install ``resolve_file_path`` returns the path unchanged, so
    this IS the durable original rather than a downloaded scratch copy.
    """
    job = IngestJob(
        source_filename="points.geojson",
        file_path=file_path,
        created_by=user_id,
        status="pending",
        user_metadata={"title": "Points"},
    )
    session.add(job)
    await session.commit()
    await session.refresh(job)
    return job


async def _drop_job(session, job_id: uuid.UUID) -> None:
    await session.execute(delete(IngestJob).where(IngestJob.id == job_id))
    await session.commit()


class TestValidationExitKeepsTheLocalOriginal:
    """The #1290 correction, applied to the copy that missed it.

    The canonical trigger needs no attacker: lowering ``UPLOAD_MAX_SIZE_MB``
    while a job sits queued fails it at worker pickup, and the exit used to
    unlink unconditionally.
    """

    async def test_a_local_upload_survives_a_worker_side_validation_failure(
        self, test_db_session, tmp_path
    ) -> None:
        from app.core.persistent_config import UPLOAD_MAX_SIZE_MB

        source = tmp_path / "points.geojson"
        source.write_bytes(_GEOJSON)
        admin_id = await _admin_id(test_db_session)
        job = await _queue_upload(
            test_db_session, file_path=str(source), user_id=admin_id
        )
        job_id = job.id

        try:
            with patch.object(UPLOAD_MAX_SIZE_MB, "get", AsyncMock(return_value=0)):
                await ingest_file.func(
                    job_id=str(job_id),
                    file_path=str(source),
                    user_id=str(admin_id),
                    attempt_id=str(job.attempt_id),
                )

            test_db_session.expire_all()
            finished = (
                await test_db_session.execute(
                    select(IngestJob).where(IngestJob.id == job_id)
                )
            ).scalar_one()
            assert finished.status == "failed", "precondition: the size check refused"
            assert "exceeds the maximum" in (finished.error_message or "")
            assert source.exists(), (
                "the validation exit deleted the uploaded file. On a "
                "local-storage install that is the only copy, and the job it "
                "just recorded as failed now has nothing to diagnose from and "
                "nothing to retry from (#1290)."
            )
        finally:
            await _drop_job(test_db_session, job_id)


class TestAnUnarchivedOriginalKeepsItsUpload:
    """A completed import deletes its upload only once the original is archived."""

    @staticmethod
    async def _fake_ogr2ogr(file_path, table_name, db_conn_str, *, schema, **kwargs):
        """Loads the one point ``_GEOJSON`` holds, as ogr2ogr would."""
        from sqlalchemy import text

        from app.core.db import async_session

        async with async_session() as session:
            await session.execute(
                text(
                    f'CREATE TABLE "{schema}"."{table_name}" '
                    "(gid serial PRIMARY KEY, name text, geom geometry(Point, 4326))"
                )
            )
            await session.execute(
                text(
                    f'INSERT INTO "{schema}"."{table_name}" (name, geom) '
                    "VALUES ('a', ST_SetSRID(ST_Point(1, 2), 4326))"
                )
            )
            await session.commit()

    async def _import(
        self,
        session,
        tmp_path,
        *,
        outcome: str,
        staged_key=None,
        extra_patches: tuple = (),
        raises: type[BaseException] | None = None,
    ):
        """Run the import on ``points.geojson``, staged in place or, with
        ``staged_key``, in object storage and downloaded to that file.

        ``outcome`` is what the archive's write does: lands, fails, or is
        cancelled, which the import then raises, as it does ``raises``.
        Returns the job id, the storage double, the local file and the job's
        stored metadata."""
        source = tmp_path / "points.geojson"
        source.write_bytes(_GEOJSON)
        file_path = staged_key or str(source)
        admin_id = await _admin_id(session)
        job = await _queue_upload(session, file_path=file_path, user_id=admin_id)
        job_id, attempt_id = job.id, job.attempt_id
        storage = AsyncMock()
        storage.put.side_effect = {
            "archived": None,
            "failed": RuntimeError("S3 unreachable"),
            "cancelled": asyncio.CancelledError(),
        }[outcome]
        ogrinfo = {
            "srid": 4326,
            "geometry_type": "Point",
            "columns": [{"name": "name", "type": "String"}],
        }
        with (
            patch(
                "app.processing.ingest.service.resolve_file_path",
                AsyncMock(return_value=str(source)),
            ),
            patch(
                "app.processing.ingest.ogr.run_ogrinfo",
                AsyncMock(return_value=ogrinfo),
            ),
            patch("app.processing.ingest.ogr.run_ogr2ogr", new=self._fake_ogr2ogr),
            patch("app.processing.ingest.metadata.grant_reader_access", AsyncMock()),
            patch(
                "app.processing.ingest.publish_followups.invalidate_catalog_cache",
                AsyncMock(),
            ),
            patch("app.processing.embeddings.helpers.defer_embedding", AsyncMock()),
            patch("app.processing.ingest.tasks_quicklook.get_storage", lambda: storage),
            patch("app.processing.ingest.tasks_staging.get_storage", lambda: storage),
            patch("app.platform.storage.get_storage", lambda: storage),
            contextlib.ExitStack() as expected,
        ):
            for extra in extra_patches:
                expected.enter_context(extra)
            if outcome == "cancelled":
                raises = asyncio.CancelledError
            if raises is not None:
                expected.enter_context(pytest.raises(raises))
            await ingest_file.func(
                job_id=str(job_id),
                file_path=file_path,
                user_id=str(admin_id),
                attempt_id=str(attempt_id),
            )
        session.expire_all()
        finished = await session.get(IngestJob, job_id)
        assert finished.status == "complete", finished.error_message
        metadata = finished.user_metadata or {}
        assert bool(metadata.get("archive_failed")) is (outcome == "failed")
        return job_id, storage, source, metadata

    @pytest.mark.parametrize("outcome", ["archived", "failed", "cancelled"])
    async def test_a_local_upload_goes_only_once_its_original_is_archived(
        self, test_db_session, tmp_path, outcome
    ) -> None:
        job_id, _storage, source, metadata = await self._import(
            test_db_session, tmp_path, outcome=outcome
        )
        try:
            kept = outcome != "archived"
            assert source.exists() is kept
            assert (ARCHIVE_PENDING_METADATA_KEY in metadata) is kept
        finally:
            await _drop_job(test_db_session, job_id)

    @pytest.mark.parametrize("outcome", ["archived", "failed", "cancelled"])
    async def test_a_presigned_upload_goes_only_once_its_original_is_archived(
        self, test_db_session, tmp_path, outcome
    ) -> None:
        frozen_key = f"staging/{uuid.uuid4()}/frozen/points.geojson"
        job_id, storage, source, metadata = await self._import(
            test_db_session, tmp_path, outcome=outcome, staged_key=frozen_key
        )
        try:
            kept = outcome != "archived"
            deleted = [call.args[0] for call in storage.delete.await_args_list]
            assert (frozen_key in deleted) is not kept
            assert (ARCHIVE_PENDING_METADATA_KEY in metadata) is kept
            assert not source.exists()
        finally:
            await _drop_job(test_db_session, job_id)

    async def test_a_later_sweep_archives_an_import_whose_archive_was_cancelled(
        self, test_db_session, tmp_path, monkeypatch
    ) -> None:
        """The publish owes the archive, so the sweep makes it, clears the mark and deletes the upload."""
        from app.core.config import settings
        from app.processing.ingest.publish_followups import (
            PUBLISH_FOLLOWUPS_FIELD,
            run_owed_publish_followups,
        )

        job_id, _storage, source, metadata = await self._import(
            test_db_session, tmp_path, outcome="cancelled"
        )
        try:
            archive_key = metadata[PUBLISH_FOLLOWUPS_FIELD]["archive_key"]
            due = {
                **metadata[PUBLISH_FOLLOWUPS_FIELD],
                "next_attempt_at": "2000-01-01T00:00:00+00:00",
            }
            await test_db_session.execute(
                update(IngestJob)
                .where(IngestJob.id == job_id)
                .values(user_metadata={**metadata, PUBLISH_FOLLOWUPS_FIELD: due})
            )
            await test_db_session.commit()
            monkeypatch.setattr(settings, "upload_staging_dir", str(tmp_path))
            storage = AsyncMock()
            storage.exists = AsyncMock(return_value=False)
            with (
                patch(
                    "app.processing.ingest.tasks_staging.get_storage", lambda: storage
                ),
                patch("app.platform.storage.get_storage", lambda: storage),
            ):
                await run_owed_publish_followups()

            assert archive_key in [call.args[0] for call in storage.put.await_args_list]
            assert not source.exists()
            test_db_session.expire_all()
            after = (await test_db_session.get(IngestJob, job_id)).user_metadata
            assert (
                not {ARCHIVE_PENDING_METADATA_KEY, PUBLISH_FOLLOWUPS_FIELD}
                & after.keys()
            )
        finally:
            await _drop_job(test_db_session, job_id)

    async def test_the_publish_commit_itself_marks_the_archive_pending(
        self, test_db_session, tmp_path
    ) -> None:
        """A task stopped right after the publish commit leaves the job marked and owing its archive."""
        from app.processing.ingest.publish_followups import PUBLISH_FOLLOWUPS_FIELD

        from app.processing.ingest.tasks_vector import _finalize_ingest

        async def _stops_after_the_commit(ctx):
            await _finalize_ingest(ctx)
            raise asyncio.CancelledError

        stopped = patch(
            "app.processing.ingest.tasks_vector._finalize_ingest",
            _stops_after_the_commit,
        )
        job_id, storage, source, metadata = await self._import(
            test_db_session,
            tmp_path,
            outcome="archived",
            extra_patches=(stopped,),
            raises=asyncio.CancelledError,
        )
        try:
            storage.put.assert_not_awaited()
            assert metadata[ARCHIVE_PENDING_METADATA_KEY] is True
            assert "archive_key" in metadata[PUBLISH_FOLLOWUPS_FIELD]
            assert source.exists()
        finally:
            await _drop_job(test_db_session, job_id)

    async def test_a_later_purge_keeps_an_import_whose_archive_never_reported(
        self, test_db_session, tmp_path, monkeypatch
    ) -> None:
        """Past retention, a cancelled archive's job and upload both survive the purge."""
        from app.core.config import settings
        from app.platform.jobs.sweep import fail_stale_jobs

        job_id, _storage, source, _metadata = await self._import(
            test_db_session, tmp_path, outcome="cancelled"
        )
        monkeypatch.setattr(settings, "upload_staging_dir", str(tmp_path))
        monkeypatch.setattr(settings, "ingest_jobs_retention_days", 30)
        old = datetime.now(timezone.utc) - timedelta(days=90)
        dataset_id = (await test_db_session.get(IngestJob, job_id)).dataset_id
        await test_db_session.execute(
            update(IngestJob)
            .where(IngestJob.id == job_id)
            .values(created_at=old, completed_at=old)
        )
        # The dataset's latest complete job is exempt, so this one must not be it.
        latest = IngestJob(dataset_id=dataset_id, status="complete")
        test_db_session.add(latest)
        await test_db_session.commit()
        latest_id = latest.id
        try:
            await fail_stale_jobs(test_db_session)

            kept = await test_db_session.scalar(
                select(IngestJob.id).where(IngestJob.id == job_id)
            )
            assert kept == job_id
            assert source.exists()
        finally:
            await _drop_job(test_db_session, job_id)
            await _drop_job(test_db_session, latest_id)


class TestVectorFailureEmitsTheOperatorNotification:
    """The terminal failure write goes through the shared helper.

    Asserted through the real task so the test covers the wiring rather than
    the helper, which ``test_event_ingest.py`` already covers on its own.
    """

    @staticmethod
    def _capture(monkeypatch, *, toggle: bool) -> list:
        from app.core.config import settings
        from app.platform.notifications import events as events_mod

        monkeypatch.setattr(settings, "notify_on_ingest_failed", toggle, raising=False)
        emitted: list = []

        async def _fake_notify(notification):
            emitted.append(notification)

        monkeypatch.setattr(events_mod, "notify", _fake_notify)
        return emitted

    @staticmethod
    def _break_ogrinfo(monkeypatch, message: str) -> None:
        # The type production raises here. A library exception
        # stores `internal_error` under ADR-002 Decision 3, so a stand-in
        # would assert the operator reads text no real failure produces.
        async def _raise(*args, **kwargs):
            raise IngestionError(message)

        monkeypatch.setattr(
            "app.processing.ingest.ogr.run_ogrinfo", _raise, raising=True
        )

    async def _run_failing_import(self, session, tmp_path, monkeypatch, message):
        source = tmp_path / "points.geojson"
        source.write_bytes(_GEOJSON)
        admin_id = await _admin_id(session)
        job = await _queue_upload(session, file_path=str(source), user_id=admin_id)
        self._break_ogrinfo(monkeypatch, message)
        with pytest.raises(IngestionError):
            await ingest_file.func(
                job_id=str(job.id),
                file_path=str(source),
                user_id=str(admin_id),
                attempt_id=str(job.attempt_id),
            )
        return job.id

    async def test_a_failed_vector_import_notifies_the_operator(
        self, test_db_session, tmp_path, monkeypatch
    ) -> None:
        emitted = self._capture(monkeypatch, toggle=True)
        message = "ogrinfo could not read the layer"
        job_id = await self._run_failing_import(
            test_db_session, tmp_path, monkeypatch, message
        )

        try:
            assert len(emitted) == 1, (
                "a vector file import failed and the operator was told "
                f"nothing (emitted={emitted})"
            )
            note = emitted[0]
            assert note.event_type == "ingest_failed"
            assert note.data.get("task") == "ingest_file", (
                "the notification must name the tail it came from, or this "
                "assertion would pass on a raster path's emission"
            )
            assert message in (note.data.get("reason") or "")

            test_db_session.expire_all()
            finished = (
                await test_db_session.execute(
                    select(IngestJob).where(IngestJob.id == job_id)
                )
            ).scalar_one()
            assert finished.status == "failed"
            assert message in (finished.error_message or "")
        finally:
            await _drop_job(test_db_session, job_id)

    async def test_nothing_is_emitted_while_the_toggle_is_off(
        self, test_db_session, tmp_path, monkeypatch
    ) -> None:
        """The negative control: the assertion above is about the toggle an
        operator actually set, not about an unconditional email."""
        emitted = self._capture(monkeypatch, toggle=False)
        job_id = await self._run_failing_import(
            test_db_session, tmp_path, monkeypatch, "ogrinfo blew up"
        )
        try:
            assert emitted == []
        finally:
            await _drop_job(test_db_session, job_id)


class TestNoImportTailStillHandRollsItsFailureWrite:
    """Structural, because the finding is that the write was COPIED.

    Four tasks pasted a narrower version of the terminal UPDATE, and each copy
    quietly dropped the redaction backstop, the pending-inclusive attempt
    fence and the notification. ``ingest_raster`` keeps its own copy on
    purpose — it is the one tail that already emits ``ingest_failed`` — and is
    named here rather than silently skipped.
    """

    def test_the_vector_and_vrt_tails_route_through_the_shared_helper(self) -> None:
        import inspect

        from app.processing.ingest import tasks_vector, tasks_vrt

        for module, funcs in (
            (tasks_vector, ("ingest_file", "ingest_service")),
            (tasks_vrt, ("ingest_vrt",)),
        ):
            for name in funcs:
                target = getattr(module, name)
                source = inspect.getsource(getattr(target, "func", target))
                assert "_cleanup_staging_on_failure" in source, (
                    f"{module.__name__}.{name} writes its own terminal "
                    "failure row instead of routing through the shared "
                    "helper, so its failures emit no ingest_failed "
                    "notification"
                )


class TestACleanupFailureCannotSwallowTheFailureWrite:
    """The order inside the shared helper.

    PostgreSQL aborts the whole transaction on any statement error, so with
    the staging DROP running first, a drop that hit a lock or statement
    timeout would leave the session unusable and the failure UPDATE that
    followed it would raise `current transaction is aborted`. The job would
    stay `running` until the stale sweep, and the reason nobody recorded would
    be the one the user needed. So the failure row is written and committed
    first.
    """

    @staticmethod
    def _break_the_drop(monkeypatch) -> None:
        """Make the DROP fail at the SERVER, which is what aborts the
        transaction. A double raised in Python would leave the session healthy
        and the reordering counterfactual would pass for the wrong reason."""
        import app.processing.ingest.metadata as metadata_mod

        real_qtable = metadata_mod._qtable

        def _malformed(table_name: str, schema: str = "data") -> str:
            real_qtable(table_name, schema=schema)  # keep the identifier checks
            return '"data"."x" ,,,'

        monkeypatch.setattr(metadata_mod, "_qtable", _malformed, raising=True)

    async def test_the_job_still_records_the_original_failure(
        self, test_db_session, monkeypatch
    ) -> None:
        from app.core.db import async_session
        from app.processing.ingest.tasks_staging import _cleanup_staging_on_failure

        admin_id = await _admin_id(test_db_session)
        job = IngestJob(
            source_filename="points.geojson",
            created_by=admin_id,
            status="running",
        )
        test_db_session.add(job)
        await test_db_session.commit()
        await test_db_session.refresh(job)
        job_id = job.id
        attempt_id = job.attempt_id

        self._break_the_drop(monkeypatch)

        try:
            async with async_session() as err_session:
                err_job = (
                    await err_session.execute(
                        select(IngestJob).where(IngestJob.id == job_id)
                    )
                ).scalar_one()
                reason = "ogr2ogr could not read the layer"
                with structlog.testing.capture_logs() as captured:
                    await _cleanup_staging_on_failure(
                        err_session,
                        staging_table="roads_staging_deadbeef",
                        job=err_job,
                        exc=IngestionError(f"{reason}\n[SQL: private payload]"),
                        task_name="ingest_file",
                        attempt_id=attempt_id,
                    )

            (cleanup,) = [entry for entry in captured if "cleanup_error" in entry]
            assert cleanup["original_error"] == reason
            assert "private payload" not in str(captured)
            test_db_session.expire_all()
            finished = (
                await test_db_session.execute(
                    select(IngestJob).where(IngestJob.id == job_id)
                )
            ).scalar_one()
            assert finished.status == "failed", (
                "a staging-table cleanup error swallowed the failure write, so "
                "the job sits running with no reason until the stale sweep"
            )
            assert "could not read the layer" in (finished.error_message or "")
            assert finished.completed_at is not None
        finally:
            await _drop_job(test_db_session, job_id)

    def test_the_drop_runs_after_the_failure_commit(self) -> None:
        """Structural, because the property is an ORDER and the behavioural
        test above can only observe one half of it."""
        import ast
        import inspect

        import app.processing.ingest.tasks_staging as ts_mod

        tree = ast.parse(inspect.getsource(ts_mod._cleanup_staging_on_failure))
        drop_lines = [
            node.lineno
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and "DROP TABLE IF EXISTS" in node.value
        ]
        status_lines = [
            node.lineno
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "fail"
            and getattr(node.func.value, "id", None) == "ledger"
        ]
        assert drop_lines and status_lines, "the helper's shape changed"
        assert min(drop_lines) > min(status_lines), (
            "the staging DROP runs before the failure UPDATE again. A DDL "
            "error aborts the transaction, and every statement after it on "
            "that session raises until a rollback."
        )


async def test_a_layer_with_no_crs_fails_with_its_code(
    test_db_session, tmp_path, monkeypatch
) -> None:
    """A spatial layer with no CRS and no override fails its job under missing_crs."""
    source = tmp_path / "points.gpkg"
    source.write_bytes(b"")
    admin_id = await _admin_id(test_db_session)
    job = await _queue_upload(test_db_session, file_path=str(source), user_id=admin_id)
    job_id = job.id

    async def _no_crs(*args, **kwargs):
        return {"srid": None, "geometry_type": "Point"}

    monkeypatch.setattr(
        "app.processing.ingest.tasks_vector._validate_upload_file_safety", AsyncMock()
    )
    monkeypatch.setattr("app.processing.ingest.ogr.run_ogrinfo", _no_crs)
    try:
        await ingest_file.func(
            job_id=str(job_id),
            file_path=str(source),
            user_id=str(admin_id),
            attempt_id=str(job.attempt_id),
        )

        test_db_session.expire_all()
        finished = await test_db_session.get(IngestJob, job_id)
        assert (finished.status, finished.error_code) == ("failed", "missing_crs")
        assert (finished.error_message or "").startswith("Missing CRS")
    finally:
        await _drop_job(test_db_session, job_id)
