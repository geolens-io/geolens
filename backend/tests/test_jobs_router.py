"""Integration tests for job status, retry, and stale cleanup endpoints."""

import uuid
from datetime import datetime, timedelta, timezone

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import pytest
import structlog
from httpx import AsyncClient
from sqlalchemy import text

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

from app.platform.jobs.models import COMMIT_ATTEMPTED_METADATA_KEY, IngestJob

from tests.factories import create_user, get_user_id
from tests.test_api_key_publish_scope import _mint
from tests.test_api_key_scope_875 import _remove_keys_minted_by_the_test  # noqa: F401


async def _create_job(
    session: "AsyncSession",
    *,
    created_by: uuid.UUID,
    status: str = "pending",
    source_filename: str = "test.geojson",
    file_path: str | None = None,
    source_url: str | None = None,
    error_message: str | None = None,
    started_at: datetime | None = None,
    heartbeat_at: datetime | None = None,
    completed_at: datetime | None = None,
    user_metadata: dict | None = None,
) -> IngestJob:
    """Insert an IngestJob directly for testing."""
    job = IngestJob(
        status=status,
        created_by=created_by,
        source_filename=source_filename,
        file_path=file_path,
        source_url=source_url,
        error_message=error_message,
        started_at=started_at,
        heartbeat_at=heartbeat_at,
        completed_at=completed_at,
        user_metadata=user_metadata,
    )
    session.add(job)
    await session.commit()
    await session.refresh(job)
    return job


# ---------------------------------------------------------------------------
# Get job status
# ---------------------------------------------------------------------------


class TestGetJobStatus:
    async def test_publish_key_cannot_distinguish_another_users_job_from_unknown(
        self, client: AsyncClient, admin_auth_header: dict, test_db_session
    ):
        _, owner_id = await create_user(client, admin_auth_header, "editor")
        job = await _create_job(
            test_db_session, created_by=uuid.UUID(owner_id), status="pending"
        )
        publish = await _mint(client, admin_auth_header, "publish")

        unreadable = await client.get(f"/jobs/{job.id}", headers=publish)
        unknown = await client.get(f"/jobs/{uuid.uuid4()}", headers=publish)

        assert unreadable.status_code == unknown.status_code == 404
        assert (
            unreadable.json()["detail"] == unknown.json()["detail"] == "Job not found"
        )

    @pytest.mark.parametrize("role", ["editor", "viewer"])
    async def test_unreadable_job_is_indistinguishable_from_unknown(
        self, client: AsyncClient, admin_auth_header: dict, test_db_session, role
    ):
        headers, _ = await create_user(client, admin_auth_header, role)
        admin_id = await get_user_id(test_db_session, "admin")
        job = await _create_job(test_db_session, created_by=admin_id)

        unreadable = await client.get(f"/jobs/{job.id}", headers=headers)
        unknown = await client.get(f"/jobs/{uuid.uuid4()}", headers=headers)

        assert unreadable.status_code == unknown.status_code == 404
        assert (
            unreadable.json()["detail"] == unknown.json()["detail"] == "Job not found"
        )

    async def test_get_job_status_as_creator(
        self, client: AsyncClient, admin_auth_header: dict, test_db_session
    ):
        """GET /jobs/{id} as job creator returns 200 with job details."""
        admin_id = await get_user_id(test_db_session, "admin")
        job = await _create_job(
            test_db_session,
            created_by=admin_id,
            status="complete",
        )

        resp = await client.get(f"/jobs/{job.id}", headers=admin_auth_header)
        assert resp.status_code == 200
        data = resp.json()
        assert data["id"] == str(job.id)
        assert data["status"] == "complete"
        assert data["source_filename"] == "test.geojson"

    async def test_get_job_not_found(
        self, client: AsyncClient, admin_auth_header: dict
    ):
        """GET /jobs/{random_uuid} returns 404."""
        resp = await client.get(f"/jobs/{uuid.uuid4()}", headers=admin_auth_header)
        assert resp.status_code == 404

    async def test_get_job_status_fanned_out_returns_200(
        self, client: AsyncClient, admin_auth_header: dict, test_db_session
    ):
        """GET /jobs/{id} for a fanned_out parent returns 200 with status='fanned_out'.

        Regression for SMOKE-v1013-F1: JobStatusResponse.status Literal was missing
        'fanned_out' (the terminal status set by POST /ingest/commit-fan-out after
        N child tasks are dispatched), causing Pydantic ValidationError → HTTP 500
        on every poll. The DB CHECK constraint accepts 'fanned_out'; the API
        response model must too.
        """
        admin_id = await get_user_id(test_db_session, "admin")
        job = await _create_job(
            test_db_session,
            created_by=admin_id,
            status="fanned_out",
        )

        resp = await client.get(f"/jobs/{job.id}", headers=admin_auth_header)
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["status"] == "fanned_out"
        assert data["id"] == str(job.id)

    async def test_get_job_unauthenticated(self, client: AsyncClient):
        """GET /jobs/{id} without auth returns 401."""
        resp = await client.get(f"/jobs/{uuid.uuid4()}")
        assert resp.status_code == 401

    async def test_get_job_other_user_forbidden(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        editor_auth_header: dict,
        test_db_session,
    ):
        """GET /jobs/{id} as non-creator non-admin returns 404."""
        admin_id = await get_user_id(test_db_session, "admin")
        job = await _create_job(test_db_session, created_by=admin_id)

        from unittest.mock import patch

        with patch(
            "app.modules.auth.dependencies.log_permission_denial"
        ) as denial_telemetry:
            resp = await client.get(f"/jobs/{job.id}", headers=editor_auth_header)

        assert resp.status_code == 404
        assert resp.json()["detail"] == "Job not found"
        denial_telemetry.assert_called_once()
        assert denial_telemetry.call_args.args[2] == "manage_users"
        assert denial_telemetry.call_args.kwargs == {"resource_type": "ingest_job"}

    async def test_denied_parameterized_route_logs_template_not_job_id(
        self,
        client: AsyncClient,
        editor_auth_header: dict,
        test_db_session,
    ):
        """Denial telemetry must not expose identifiers embedded in URL paths."""
        from unittest.mock import patch

        admin_id = await get_user_id(test_db_session, "admin")
        job = await _create_job(test_db_session, created_by=admin_id)

        with patch("app.modules.auth.dependencies.log") as denial_log:
            response = await client.get(f"/jobs/{job.id}", headers=editor_auth_header)

        assert response.status_code == 404
        assert response.json()["detail"] == "Job not found"
        denial_log.warning.assert_called_once()
        fields = denial_log.warning.call_args.kwargs
        assert fields["path"] == "/jobs/{job_id}"
        assert str(job.id) not in repr(fields)

    async def test_cross_user_access_delegates_to_permission_extension(
        self,
        client: AsyncClient,
        editor_auth_header: dict,
        test_db_session,
    ):
        """A capability extension can grant cross-user access without an admin role."""
        import app.platform.extensions as ext_mod
        from app.platform.extensions.defaults import DefaultPermissionExtension

        admin_id = await get_user_id(test_db_session, "admin")
        job = await _create_job(test_db_session, created_by=admin_id)
        seen_resource = None

        class JobManagerExtension(DefaultPermissionExtension):
            async def check_permission(
                self,
                db,
                user,
                capability,
                *,
                user_roles,
                permission_matrix=None,
                resource=None,
            ):
                nonlocal seen_resource
                if capability == "manage_users":
                    seen_resource = resource
                    return True
                return await super().check_permission(
                    db,
                    user,
                    capability,
                    user_roles=user_roles,
                    permission_matrix=permission_matrix,
                    resource=resource,
                )

        previous = ext_mod._extensions.get("permission")
        ext_mod._extensions["permission"] = JobManagerExtension()
        try:
            resp = await client.get(f"/jobs/{job.id}", headers=editor_auth_header)
        finally:
            if previous is None:
                ext_mod._extensions.pop("permission", None)
            else:
                ext_mod._extensions["permission"] = previous

        assert resp.status_code == 200
        assert seen_resource is not None
        assert seen_resource.id == job.id

    async def test_get_job_auto_fails_stale_running(
        self, client: AsyncClient, admin_auth_header: dict, test_db_session
    ):
        """GET /jobs/{id} auto-fails a job running for >1 hour."""
        admin_id = await get_user_id(test_db_session, "admin")
        stale_start = datetime.now(timezone.utc) - timedelta(hours=2)
        job = await _create_job(
            test_db_session,
            created_by=admin_id,
            status="running",
            started_at=stale_start,
        )

        resp = await client.get(f"/jobs/{job.id}", headers=admin_auth_header)
        assert resp.status_code == 200
        assert resp.json()["status"] == "failed"
        assert resp.json()["error_message"] == "Stale: running for over 60 minutes"
        assert resp.json()["error_code"] == "worker_lost"

    async def test_get_job_auto_fails_analysis_job_at_materialize_lease(
        self, client: AsyncClient, admin_auth_header: dict, test_db_session
    ):
        """An analysis job's lease is the short materialize window.

        The route the frontend polls flips a hard-killed worker's analysis
        job to failed within ANALYSIS_MATERIALIZE_LEASE_SECONDS (not the
        60-minute backstop), so the Analysis panel's Create button re-enables
        at the same moment the server-side cap would admit a new materialize.
        A NON-analysis job with the same staleness stays running — remote
        service imports legitimately outlive the short lease.
        """
        admin_id = await get_user_id(test_db_session, "admin")
        ten_min_ago = datetime.now(timezone.utc) - timedelta(minutes=10)

        analysis = await _create_job(
            test_db_session,
            created_by=admin_id,
            status="running",
            started_at=ten_min_ago,
            heartbeat_at=ten_min_ago,
            user_metadata={"analysis": {"operation": "buffer"}},
        )
        ingest = await _create_job(
            test_db_session,
            created_by=admin_id,
            status="running",
            started_at=ten_min_ago,
            heartbeat_at=ten_min_ago,
        )

        resp = await client.get(f"/jobs/{analysis.id}", headers=admin_auth_header)
        assert resp.status_code == 200
        assert resp.json()["status"] == "failed"
        assert resp.json()["error_message"] == "Stale: running for over 5 minutes"

        resp = await client.get(f"/jobs/{ingest.id}", headers=admin_auth_header)
        assert resp.status_code == 200
        assert resp.json()["status"] == "running"
        ingest.status = "failed"
        await test_db_session.commit()

    async def test_get_job_keeps_old_job_running_with_fresh_heartbeat(
        self, client: AsyncClient, admin_auth_header: dict, test_db_session
    ):
        """A long-running job remains active while its worker renews its lease."""
        admin_id = await get_user_id(test_db_session, "admin")
        job = await _create_job(
            test_db_session,
            created_by=admin_id,
            status="running",
            started_at=datetime.now(timezone.utc) - timedelta(hours=2),
            heartbeat_at=datetime.now(timezone.utc) - timedelta(seconds=5),
        )

        resp = await client.get(f"/jobs/{job.id}", headers=admin_auth_header)

        assert resp.status_code == 200
        assert resp.json()["status"] == "running"

    async def test_worker_can_renew_running_job_lease(self, test_db_session):
        from app.platform.jobs.heartbeat import renew_ingest_job_heartbeat

        admin_id = await get_user_id(test_db_session, "admin")
        job = await _create_job(
            test_db_session,
            created_by=admin_id,
            status="running",
            started_at=datetime.now(timezone.utc) - timedelta(hours=2),
        )

        assert await renew_ingest_job_heartbeat(job.id, job.attempt_id) is True
        await test_db_session.refresh(job)
        assert job.heartbeat_at is not None
        assert job.heartbeat_at > datetime.now(timezone.utc) - timedelta(minutes=1)

    async def test_get_job_auto_fails_stale_pending(
        self, client: AsyncClient, admin_auth_header: dict, test_db_session
    ):
        """GET /jobs/{id} auto-fails a job pending for >1 hour."""
        admin_id = await get_user_id(test_db_session, "admin")
        job = await _create_job(
            test_db_session,
            created_by=admin_id,
            status="pending",
            # The row this test is about is one whose dispatch was
            # attempted and never landed. An unstamped pending row is an
            # upload nobody committed, which the poll settles `cancelled`.
            # A dispatch restarts the pending clock, so it is dated too.
            user_metadata={
                COMMIT_ATTEMPTED_METADATA_KEY: (
                    datetime.now(timezone.utc) - timedelta(hours=2)
                ).isoformat()
            },
        )
        # Backdate created_at to 2 hours ago
        await test_db_session.execute(
            text(
                "UPDATE catalog.ingest_jobs SET created_at = NOW() - INTERVAL '2 hours' "
                "WHERE id = :job_id"
            ),
            {"job_id": str(job.id)},
        )
        await test_db_session.commit()

        resp = await client.get(f"/jobs/{job.id}", headers=admin_auth_header)
        assert resp.status_code == 200
        assert resp.json()["status"] == "failed"
        assert "Stale" in resp.json()["error_message"]

    async def test_get_job_default_warnings_empty(
        self, client: AsyncClient, admin_auth_header: dict, test_db_session
    ):
        """S3: clean jobs return empty warnings/archive_failed/temporal_parse_errors."""
        admin_id = await get_user_id(test_db_session, "admin")
        job = await _create_job(test_db_session, created_by=admin_id, status="complete")

        resp = await client.get(f"/jobs/{job.id}", headers=admin_auth_header)
        assert resp.status_code == 200
        data = resp.json()
        assert data["warnings"] == []
        assert data["archive_failed"] is False
        assert data["temporal_parse_errors"] == {}
        assert data["warning_message"] is None

    async def test_get_job_surfaces_reserved_rename_warnings(
        self, client: AsyncClient, admin_auth_header: dict, test_db_session
    ):
        """S3: structured reserved_rename warnings surface via JobStatusResponse."""
        admin_id = await get_user_id(test_db_session, "admin")
        job = await _create_job(test_db_session, created_by=admin_id, status="complete")
        # Directly stamp user_metadata to simulate what _append_job_warning
        # writes at the end of ingest_file.
        job.user_metadata = {
            "title": "Cities",
            "warnings": [
                {
                    "kind": "reserved_rename",
                    "details": [
                        {"original": "geom", "renamed": "src_geom"},
                        {"original": "gid", "renamed": "src_gid"},
                    ],
                }
            ],
        }
        await test_db_session.commit()

        resp = await client.get(f"/jobs/{job.id}", headers=admin_auth_header)
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["warnings"]) == 1
        assert data["warnings"][0]["kind"] == "reserved_rename"
        renames = data["warnings"][0]["details"]
        originals = {r["original"] for r in renames}
        assert originals == {"geom", "gid"}

    async def test_get_job_surfaces_mercator_clip_warning(
        self, client: AsyncClient, admin_auth_header: dict, test_db_session
    ):
        """The Mercator-clamp drop count reaches the job status API.

        Built through the real producer chain (clip accounting ->
        ``_append_mercator_clip_warning`` -> ``user_metadata``) rather than a
        hand-written dict, so the whole channel is under test and a producer
        rename cannot leave this passing against a stale literal.
        """
        from app.processing.ingest.tasks_common import _append_mercator_clip_warning

        admin_id = await get_user_id(test_db_session, "admin")
        job = await _create_job(test_db_session, created_by=admin_id, status="complete")
        job.user_metadata = {"title": "Antarctic stations"}
        _append_mercator_clip_warning(
            job,
            {
                "shifted_longitudes": False,
                "dropped_features": 12,
                "clipped_features": 3,
            },
        )
        await test_db_session.commit()

        resp = await client.get(f"/jobs/{job.id}", headers=admin_auth_header)
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["warnings"]) == 1
        assert data["warnings"][0] == {
            "kind": "mercator_clip",
            # `clip_skipped` and `polar_only` are additive detail fields with a
            # False default, so a stored warning without them still validates and
            # serializes with the flags present and clear.
            "details": {
                "dropped_features": 12,
                "clipped_features": 3,
                "clip_skipped": False,
                "polar_only": False,
            },
        }

    async def test_get_job_surfaces_a_polar_only_clip(
        self, client: AsyncClient, admin_auth_header: dict, test_db_session
    ):
        from app.processing.ingest.tasks_common import _append_mercator_clip_warning

        admin_id = await get_user_id(test_db_session, "admin")
        job = await _create_job(test_db_session, created_by=admin_id, status="complete")
        job.user_metadata = {"title": "World countries"}
        _append_mercator_clip_warning(
            job,
            {
                "shifted_longitudes": False,
                "dropped_features": 1,
                "clipped_features": 2,
                "polar_only": True,
            },
        )
        await test_db_session.commit()

        resp = await client.get(f"/jobs/{job.id}", headers=admin_auth_header)

        assert resp.json()["warnings"][0]["details"]["polar_only"] is True

    async def test_get_job_surfaces_the_features_that_lost_z_or_m(
        self, client: AsyncClient, admin_auth_header: dict, test_db_session
    ):
        from app.processing.ingest.tasks_common import _append_job_warning
        from app.processing.ingest.warnings import make_zm_dropped_warning

        admin_id = await get_user_id(test_db_session, "admin")
        job = await _create_job(test_db_session, created_by=admin_id, status="complete")
        job.user_metadata = {"title": "Survey points"}
        assert make_zm_dropped_warning(0) is None
        _append_job_warning(job, make_zm_dropped_warning(7))
        await test_db_session.commit()

        resp = await client.get(f"/jobs/{job.id}", headers=admin_auth_header)

        assert resp.status_code == 200
        assert resp.json()["warnings"] == [
            {"kind": "zm_dropped", "details": {"features": 7}}
        ]

    async def test_get_job_surfaces_archive_failed(
        self, client: AsyncClient, admin_auth_header: dict, test_db_session
    ):
        """S3: archive_failed=True surfaces when storage put failed."""
        admin_id = await get_user_id(test_db_session, "admin")
        job = await _create_job(test_db_session, created_by=admin_id, status="complete")
        job.user_metadata = {
            "archive_failed": True,
            "archive_error": "S3 unreachable after 3 retries",
        }
        await test_db_session.commit()

        resp = await client.get(f"/jobs/{job.id}", headers=admin_auth_header)
        assert resp.status_code == 200
        assert resp.json()["archive_failed"] is True

    @pytest.mark.parametrize("key", ["retention_paused", "source_parts_skipped"])
    @pytest.mark.parametrize("stored", ["seen_at", {"column": "seen_at"}])
    async def test_get_job_drops_a_malformed_outcome(
        self, client: AsyncClient, admin_auth_header: dict, test_db_session, key, stored
    ):
        admin_id = await get_user_id(test_db_session, "admin")
        job = await _create_job(test_db_session, created_by=admin_id, status="complete")
        job.user_metadata = {key: stored}
        await test_db_session.commit()

        with structlog.testing.capture_logs() as logs:
            resp = await client.get(f"/jobs/{job.id}", headers=admin_auth_header)
        assert resp.status_code == 200
        assert resp.json()[key] is None
        [dropped] = [e for e in logs if e.get("outcome") == key]
        assert "seen_at" not in str(dropped)

    async def test_get_job_reports_a_quicklook_still_owed(
        self, client: AsyncClient, admin_auth_header: dict, test_db_session
    ):
        """quicklook_pending holds from publication until the image's pointer lands."""
        admin_id = await get_user_id(test_db_session, "admin")
        job = await _create_job(test_db_session, created_by=admin_id, status="complete")
        job.user_metadata = {
            "publish_obligations": {"quicklook": "t_abc", "embedding": True}
        }
        await test_db_session.commit()

        resp = await client.get(f"/jobs/{job.id}", headers=admin_auth_header)
        assert resp.json()["quicklook_pending"] is True

        job.user_metadata = {"publish_obligations": {"embedding": True}}
        await test_db_session.commit()

        resp = await client.get(f"/jobs/{job.id}", headers=admin_auth_header)
        assert resp.json()["quicklook_pending"] is False

    async def test_get_job_surfaces_temporal_parse_errors(
        self, client: AsyncClient, admin_auth_header: dict, test_db_session
    ):
        """N5: unparseable temporal fields are surfaced to the client."""
        admin_id = await get_user_id(test_db_session, "admin")
        job = await _create_job(test_db_session, created_by=admin_id, status="complete")
        job.user_metadata = {
            "temporal_parse_errors": {
                "temporal_start": "not-a-date",
                "temporal_end": "2024-13-99",
            }
        }
        await test_db_session.commit()

        resp = await client.get(f"/jobs/{job.id}", headers=admin_auth_header)
        assert resp.status_code == 200
        errors = resp.json()["temporal_parse_errors"]
        assert errors == {
            "temporal_start": "not-a-date",
            "temporal_end": "2024-13-99",
        }

    async def test_get_job_surfaces_legacy_collision_warning_message(
        self, client: AsyncClient, admin_auth_header: dict, test_db_session
    ):
        """Legacy scalar warning_message still surfaces for table-name collisions."""
        admin_id = await get_user_id(test_db_session, "admin")
        job = await _create_job(test_db_session, created_by=admin_id, status="complete")
        job.user_metadata = {
            "collision_warning": "Table 'cities' already exists, using 'cities_2'",
        }
        await test_db_session.commit()

        resp = await client.get(f"/jobs/{job.id}", headers=admin_auth_header)
        assert resp.status_code == 200
        assert "cities_2" in resp.json()["warning_message"]

    async def test_get_job_ignores_malformed_warnings(
        self, client: AsyncClient, admin_auth_header: dict, test_db_session
    ):
        """Router must not crash when user_metadata contains unexpected shapes."""
        admin_id = await get_user_id(test_db_session, "admin")
        job = await _create_job(test_db_session, created_by=admin_id, status="complete")
        # warnings is a scalar (wrong), temporal_parse_errors is a list (wrong).
        # Both should be ignored without raising.
        job.user_metadata = {
            "warnings": "not a list",
            "temporal_parse_errors": ["also", "wrong"],
            "archive_failed": "truthy-string",
        }
        await test_db_session.commit()

        resp = await client.get(f"/jobs/{job.id}", headers=admin_auth_header)
        assert resp.status_code == 200
        data = resp.json()
        assert data["warnings"] == []  # malformed scalar dropped
        assert data["temporal_parse_errors"] == {}  # malformed list dropped
        assert data["archive_failed"] is True  # truthy coerces via bool()

    async def test_get_job_drops_unknown_warning_kind(
        self, client: AsyncClient, admin_auth_header: dict, test_db_session
    ):
        """Unknown warning ``kind`` values are dropped, not proxied.

        Regression for the contract-drift scenario: if a future task emits a
        warning kind the Pydantic union does not recognize, ``JobStatusResponse``
        must still serialize cleanly (with the unknown entry skipped) instead
        of 500ing the endpoint.
        """
        admin_id = await get_user_id(test_db_session, "admin")
        job = await _create_job(test_db_session, created_by=admin_id, status="complete")
        job.user_metadata = {
            "warnings": [
                # Good entry — should surface.
                {
                    "kind": "reserved_rename",
                    "details": [{"original": "gid", "renamed": "src_gid"}],
                },
                # Unknown kind — should be dropped without error.
                {"kind": "future_kind_nobody_added_yet", "details": []},
                # Malformed entry (missing required field) — dropped too.
                {"kind": "reserved_rename"},
            ],
        }
        await test_db_session.commit()

        resp = await client.get(f"/jobs/{job.id}", headers=admin_auth_header)
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["warnings"]) == 1
        assert data["warnings"][0]["kind"] == "reserved_rename"
        assert data["warnings"][0]["details"] == [
            {"original": "gid", "renamed": "src_gid"}
        ]

    async def test_get_job_drops_a_warning_whose_kind_is_not_a_string(
        self, client: AsyncClient, admin_auth_header: dict, test_db_session
    ):
        admin_id = await get_user_id(test_db_session, "admin")
        job = await _create_job(test_db_session, created_by=admin_id, status="complete")
        job.user_metadata = {
            "warnings": [
                {"kind": ["reserved_rename"], "details": []},
                {"kind": {"name": "zm_dropped"}, "details": []},
                {
                    "kind": "reserved_rename",
                    "details": [{"original": "gid", "renamed": "src_gid"}],
                },
            ],
        }
        await test_db_session.commit()

        single = await client.get(f"/jobs/{job.id}", headers=admin_auth_header)
        batch = await client.post(
            "/jobs/status", json={"job_ids": [str(job.id)]}, headers=admin_auth_header
        )

        assert single.status_code == 200, single.text
        assert [w["kind"] for w in single.json()["warnings"]] == ["reserved_rename"]
        assert batch.status_code == 200, batch.text

    async def test_get_job_drops_unknown_temporal_parse_error_keys(
        self, client: AsyncClient, admin_auth_header: dict, test_db_session
    ):
        """``temporal_parse_errors`` keys are narrowed to the contract set.

        An upstream bug that emits ``temporal_created`` (unknown key) must not
        make the whole response fail Pydantic ``Literal`` validation — the
        router filters the dict before handing it to the schema.
        """
        admin_id = await get_user_id(test_db_session, "admin")
        job = await _create_job(test_db_session, created_by=admin_id, status="complete")
        job.user_metadata = {
            "temporal_parse_errors": {
                "temporal_start": "bad-value",
                "temporal_end": "also-bad",
                "temporal_bogus": "should-be-dropped",
            }
        }
        await test_db_session.commit()

        resp = await client.get(f"/jobs/{job.id}", headers=admin_auth_header)
        assert resp.status_code == 200
        errors = resp.json()["temporal_parse_errors"]
        assert errors == {
            "temporal_start": "bad-value",
            "temporal_end": "also-bad",
        }
        assert "temporal_bogus" not in errors

    async def test_job_status_includes_progress_fields_default_none(
        self, client: AsyncClient, admin_auth_header: dict, test_db_session
    ):
        """New progress fields default to None when never written.

        Pre-existing jobs (or any job before workers populate the new columns)
        must continue to validate as JobStatusResponse — the three new fields
        are optional and default to None.
        """
        admin_id = await get_user_id(test_db_session, "admin")
        job = await _create_job(test_db_session, created_by=admin_id, status="pending")

        resp = await client.get(f"/jobs/{job.id}", headers=admin_auth_header)
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert "progress" in data and data["progress"] is None
        assert "current_step" in data and data["current_step"] is None
        assert "rows_processed" in data and data["rows_processed"] is None

    async def test_job_status_returns_written_progress_values(
        self, client: AsyncClient, admin_auth_header: dict, test_db_session
    ):
        """Worker-written progress values surface via the API."""
        admin_id = await get_user_id(test_db_session, "admin")
        job = await _create_job(test_db_session, created_by=admin_id, status="running")

        # Simulate a worker mid-flight progress write.
        await test_db_session.execute(
            text(
                "UPDATE catalog.ingest_jobs "
                "SET progress = 0.5, current_step = 'ogr2ogr', rows_processed = 1234 "
                "WHERE id = :job_id"
            ),
            {"job_id": str(job.id)},
        )
        await test_db_session.commit()

        resp = await client.get(f"/jobs/{job.id}", headers=admin_auth_header)
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["progress"] == 0.5
        assert data["current_step"] == "ogr2ogr"
        assert data["rows_processed"] == 1234


# ---------------------------------------------------------------------------
# Pydantic contract bounds for new progress fields
# ---------------------------------------------------------------------------


def test_job_status_response_rejects_out_of_range_progress():
    """``progress`` field rejects values outside [0.0, 1.0]."""
    from pydantic import ValidationError

    from app.platform.jobs.schemas import JobStatusResponse

    base_kwargs = {
        "id": uuid.uuid4(),
        "status": "running",
        "dataset_id": None,
        "source_filename": "x.geojson",
        "error_message": None,
        "can_retry": False,
        "retry_reason": None,
        "started_at": None,
        "completed_at": None,
        "created_at": datetime.now(timezone.utc),
    }

    # Happy path: in-range progress + valid current_step + non-negative rows.
    JobStatusResponse(
        **base_kwargs, progress=0.42, current_step="ogr2ogr", rows_processed=10000
    )

    # ge=0.0
    with pytest.raises(ValidationError):
        JobStatusResponse(**base_kwargs, progress=-0.1)

    # le=1.0
    with pytest.raises(ValidationError):
        JobStatusResponse(**base_kwargs, progress=1.5)

    # current_step Literal allowlist
    with pytest.raises(ValidationError):
        JobStatusResponse(**base_kwargs, current_step="bogus")

    # rows_processed ge=0
    with pytest.raises(ValidationError):
        JobStatusResponse(**base_kwargs, rows_processed=-1)


# ---------------------------------------------------------------------------
# S3: Get job status by dataset_id
# ---------------------------------------------------------------------------


class TestGetJobStatusByDataset:
    """S3 completion: look up ingest warnings by dataset_id.

    Powers the permanent warnings banner on the dataset detail page — the
    dataset doesn't store ingest warnings directly, so the UI fetches the
    most recent completed job for the dataset and renders any warnings
    attached to it.
    """

    async def test_returns_404_for_unknown_dataset(
        self, client: AsyncClient, admin_auth_header: dict
    ):
        resp = await client.get(
            f"/jobs/by-dataset/{uuid.uuid4()}", headers=admin_auth_header
        )
        assert resp.status_code == 404

    async def test_returns_200_null_when_dataset_has_no_job(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session,
    ):
        """Dataset visible but with no ingest job → 200 + null (not 404).

        Remote/STAC/registered datasets have no ingest job; a 404 here would
        pollute the browser console on the dataset detail page, so the server
        returns a null body instead.
        """
        from tests.factories import create_dataset

        admin_id = await get_user_id(test_db_session, "admin")
        dataset = await create_dataset(
            test_db_session,
            created_by=admin_id,
            visibility="public",
        )

        resp = await client.get(
            f"/jobs/by-dataset/{dataset.id}", headers=admin_auth_header
        )
        assert resp.status_code == 200
        assert resp.json() is None

    async def test_returns_warnings_for_dataset_with_job(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session,
    ):
        """Dataset with a completed job surfaces warnings via the new endpoint."""
        from tests.factories import create_dataset

        admin_id = await get_user_id(test_db_session, "admin")
        dataset = await create_dataset(
            test_db_session,
            created_by=admin_id,
            visibility="public",
        )

        job = await _create_job(test_db_session, created_by=admin_id, status="complete")
        job.dataset_id = dataset.id
        job.user_metadata = {
            "warnings": [
                {
                    "kind": "reserved_rename",
                    "details": [{"original": "gid", "renamed": "src_gid"}],
                }
            ],
            "archive_failed": True,
        }
        await test_db_session.commit()

        resp = await client.get(
            f"/jobs/by-dataset/{dataset.id}", headers=admin_auth_header
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["dataset_id"] == str(dataset.id)
        assert len(data["warnings"]) == 1
        assert data["warnings"][0]["kind"] == "reserved_rename"
        assert data["archive_failed"] is True

    async def test_returns_most_recent_job_when_multiple_exist(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session,
    ):
        """Re-ingest / reupload can create multiple jobs for one dataset."""
        from tests.factories import create_dataset

        admin_id = await get_user_id(test_db_session, "admin")
        dataset = await create_dataset(
            test_db_session,
            created_by=admin_id,
            visibility="public",
        )

        older = await _create_job(
            test_db_session, created_by=admin_id, status="complete"
        )
        older.dataset_id = dataset.id
        older.user_metadata = {"stamp": "older"}
        await test_db_session.commit()

        newer = await _create_job(
            test_db_session, created_by=admin_id, status="complete"
        )
        newer.dataset_id = dataset.id
        newer.user_metadata = {"stamp": "newer"}
        # Ensure a distinct, later created_at so ORDER BY is deterministic.
        await test_db_session.execute(
            text(
                "UPDATE catalog.ingest_jobs "
                "SET created_at = NOW() + INTERVAL '1 second' "
                "WHERE id = :job_id"
            ),
            {"job_id": str(newer.id)},
        )
        await test_db_session.commit()

        resp = await client.get(
            f"/jobs/by-dataset/{dataset.id}", headers=admin_auth_header
        )
        assert resp.status_code == 200
        # id should match the newer job, not the older one.
        assert resp.json()["id"] == str(newer.id)

    async def test_404_when_dataset_not_visible_to_user(
        self,
        client: AsyncClient,
        editor_auth_header: dict,
        admin_auth_header: dict,
        test_db_session,
    ):
        """Users who can't see the dataset cannot leak job existence via 403."""
        from tests.factories import create_dataset

        admin_id = await get_user_id(test_db_session, "admin")
        # Private dataset owned by admin — editor cannot see it.
        dataset = await create_dataset(
            test_db_session,
            created_by=admin_id,
            visibility="private",
        )
        job = await _create_job(test_db_session, created_by=admin_id, status="complete")
        job.dataset_id = dataset.id
        await test_db_session.commit()

        resp = await client.get(
            f"/jobs/by-dataset/{dataset.id}", headers=editor_auth_header
        )
        # Non-visible dataset should return 404, not 403 or 200.
        assert resp.status_code == 404

    # ------------------------------------------------------------------
    # Who sees the job DETAIL, as opposed to who sees that a
    # job exists. The dataset gate is a visibility check and admits any
    # signed-in reader of a public or internal dataset, so these three cases
    # pin the disclosure decision separately from it: a stranger, the job's
    # creator, and the dataset's owner.
    # ------------------------------------------------------------------

    async def _seed_detail_rich_job(
        self,
        test_db_session,
        *,
        dataset_owner: uuid.UUID,
        job_creator: uuid.UUID,
    ):
        """A public dataset plus a failed job carrying every redactable field."""
        from tests.factories import create_dataset

        dataset = await create_dataset(
            test_db_session,
            created_by=dataset_owner,
            visibility="public",
        )
        job = await _create_job(
            test_db_session,
            created_by=job_creator,
            status="failed",
            source_filename="quarterly-internal-extract.geojson",
            error_message="ogr2ogr failed reading /srv/private-staging/parcels.gdb",
        )
        job.dataset_id = dataset.id
        job.error_code = "worker_lost"
        job.progress = 0.5
        job.current_step = "ogr2ogr"
        job.rows_processed = 120
        job.user_metadata = {
            "collision_warning": "table parcels_2026 already existed",
            "warnings": [
                {
                    "kind": "reserved_rename",
                    "details": [{"original": "owner_ref", "renamed": "src_owner_ref"}],
                }
            ],
            "archive_failed": True,
            "rows_failed": 7,
            "temporal_parse_errors": {"temporal_start": "not-a-date-1998"},
            "retention_paused": {"column": "inspected_on", "days": 30},
        }
        await test_db_session.commit()
        return dataset, job

    async def test_third_party_on_a_public_dataset_gets_the_redacted_projection(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session,
    ):
        """A signed-in stranger sees the timeline, not the run's content.

        The case the sibling refresh-runs redaction was written for and this
        endpoint missed: not anonymous (that is 401 here), but a NAMED reader
        with no claim on the dataset or the job.
        """
        from tests.conftest import _create_test_user

        admin_id = await get_user_id(test_db_session, "admin")
        stranger_header, _ = await _create_test_user(
            client, admin_auth_header, "editor"
        )
        dataset, job = await self._seed_detail_rich_job(
            test_db_session, dataset_owner=admin_id, job_creator=admin_id
        )

        resp = await client.get(
            f"/jobs/by-dataset/{dataset.id}", headers=stranger_header
        )
        assert resp.status_code == 200
        data = resp.json()

        # Kept: the job exists, how it ended, and when.
        assert data["id"] == str(job.id)
        assert data["dataset_id"] == str(dataset.id)
        assert data["status"] == "failed"
        assert data["created_at"] is not None

        # Redacted: every field enumerated on _redacted_job_status.
        assert data["error_message"] is None
        assert data["error_code"] is None
        assert data["source_filename"] is None
        assert data["warning_message"] is None
        assert data["warnings"] == []
        assert data["progress"] is None
        assert data["current_step"] is None
        assert data["rows_processed"] is None
        assert data["rows_failed"] is None
        assert data["archive_failed"] is False
        assert data["temporal_parse_errors"] == {}
        assert data["can_retry"] is False
        assert data["retry_reason"] is None

        # Whole-body check, so a field added to the schema later without a
        # decision cannot smuggle any of this back out under a new name.
        body = resp.text
        for leaked in (
            "private-staging",
            "quarterly-internal-extract",
            "owner_ref",
            "parcels_2026",
            "not-a-date-1998",
            "inspected_on",
        ):
            assert leaked not in body, f"{leaked} reached a third-party reader"

    async def test_job_creator_sees_the_full_payload(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session,
    ):
        """The creator's own run, on a dataset owned by someone else."""
        from tests.conftest import _create_test_user

        admin_id = await get_user_id(test_db_session, "admin")
        creator_header, creator_id = await _create_test_user(
            client, admin_auth_header, "editor"
        )
        dataset, _ = await self._seed_detail_rich_job(
            test_db_session,
            dataset_owner=admin_id,
            job_creator=uuid.UUID(creator_id),
        )

        resp = await client.get(
            f"/jobs/by-dataset/{dataset.id}", headers=creator_header
        )
        assert resp.status_code == 200
        data = resp.json()
        assert (
            data["error_message"]
            == "ogr2ogr failed reading /srv/private-staging/parcels.gdb"
        )
        assert data["error_code"] == "worker_lost"
        assert data["source_filename"] == "quarterly-internal-extract.geojson"
        assert data["warnings"][0]["kind"] == "reserved_rename"
        assert data["rows_failed"] == 7
        assert data["retry_reason"] is not None

    async def test_dataset_owner_sees_the_full_payload_for_another_users_job(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session,
    ):
        """The provenance arm: owner of the dataset, not creator of the job."""
        from tests.conftest import _create_test_user

        admin_id = await get_user_id(test_db_session, "admin")
        owner_header, owner_id = await _create_test_user(
            client, admin_auth_header, "editor"
        )
        dataset, _ = await self._seed_detail_rich_job(
            test_db_session,
            dataset_owner=uuid.UUID(owner_id),
            job_creator=admin_id,
        )

        resp = await client.get(f"/jobs/by-dataset/{dataset.id}", headers=owner_header)
        assert resp.status_code == 200
        data = resp.json()
        assert (
            data["error_message"]
            == "ogr2ogr failed reading /srv/private-staging/parcels.gdb"
        )
        assert data["source_filename"] == "quarterly-internal-extract.geojson"
        assert data["archive_failed"] is True
        assert data["rows_processed"] == 120

    async def test_admin_sees_the_full_payload_for_another_users_job(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        editor_auth_header: dict,
        test_db_session,
    ):
        """Admins keep the operator view the retry and cleanup surfaces need."""
        from tests.conftest import _create_test_user

        _, other_id = await _create_test_user(client, admin_auth_header, "editor")
        dataset, _ = await self._seed_detail_rich_job(
            test_db_session,
            dataset_owner=uuid.UUID(other_id),
            job_creator=uuid.UUID(other_id),
        )

        resp = await client.get(
            f"/jobs/by-dataset/{dataset.id}", headers=admin_auth_header
        )
        assert resp.status_code == 200
        assert resp.json()["source_filename"] == "quarterly-internal-extract.geojson"

    async def test_unauthenticated_rejected(self, client: AsyncClient):
        resp = await client.get(f"/jobs/by-dataset/{uuid.uuid4()}")
        assert resp.status_code == 401


# ---------------------------------------------------------------------------
# Retry job
# ---------------------------------------------------------------------------


class TestRetryJob:
    async def test_publish_key_cannot_retry_another_users_job_with_public_metadata(
        self, client: AsyncClient, admin_auth_header: dict, test_db_session
    ):
        """A non-owner's publish key gets 404 when user_metadata sets visibility public."""
        _, owner_id = await create_user(client, admin_auth_header, "editor")
        job = await _create_job(
            test_db_session,
            created_by=uuid.UUID(owner_id),
            status="failed",
            user_metadata={"visibility": "public"},
        )
        publish = await _mint(client, admin_auth_header, "publish")

        resp = await client.post(f"/jobs/{job.id}/retry", headers=publish)

        assert resp.status_code == 404, resp.text
        assert resp.json()["detail"] == "Job not found"

    async def test_publish_key_cannot_distinguish_another_users_job_from_unknown(
        self, client: AsyncClient, admin_auth_header: dict, test_db_session
    ):
        _, owner_id = await create_user(client, admin_auth_header, "editor")
        job = await _create_job(
            test_db_session, created_by=uuid.UUID(owner_id), status="failed"
        )
        publish = await _mint(client, admin_auth_header, "publish")

        unreadable = await client.post(f"/jobs/{job.id}/retry", headers=publish)
        unknown = await client.post(f"/jobs/{uuid.uuid4()}/retry", headers=publish)

        assert unreadable.status_code == unknown.status_code == 404
        assert (
            unreadable.json()["detail"] == unknown.json()["detail"] == "Job not found"
        )

    async def test_unreadable_job_is_indistinguishable_from_unknown(
        self, client: AsyncClient, editor_auth_header: dict, test_db_session
    ):
        admin_id = await get_user_id(test_db_session, "admin")
        job = await _create_job(test_db_session, created_by=admin_id, status="failed")

        unreadable = await client.post(
            f"/jobs/{job.id}/retry", headers=editor_auth_header
        )
        unknown = await client.post(
            f"/jobs/{uuid.uuid4()}/retry", headers=editor_auth_header
        )

        assert unreadable.status_code == unknown.status_code == 404
        assert (
            unreadable.json()["detail"] == unknown.json()["detail"] == "Job not found"
        )

    async def test_retry_not_found(self, client: AsyncClient, admin_auth_header: dict):
        """POST /jobs/{random_uuid}/retry returns 404."""
        resp = await client.post(
            f"/jobs/{uuid.uuid4()}/retry", headers=admin_auth_header
        )
        assert resp.status_code == 404

    async def test_retry_non_failed_job_rejected(
        self, client: AsyncClient, admin_auth_header: dict, test_db_session
    ):
        """POST /jobs/{id}/retry on a pending job returns 400."""
        admin_id = await get_user_id(test_db_session, "admin")
        job = await _create_job(test_db_session, created_by=admin_id, status="pending")

        resp = await client.post(f"/jobs/{job.id}/retry", headers=admin_auth_header)
        assert resp.status_code == 400
        assert "Only failed jobs" in resp.json()["detail"]

    async def test_retry_unauthenticated(self, client: AsyncClient):
        """POST /jobs/{id}/retry without auth returns 401."""
        resp = await client.post(f"/jobs/{uuid.uuid4()}/retry")
        assert resp.status_code == 401

    async def test_retry_viewer_forbidden(
        self, client: AsyncClient, viewer_auth_header: dict
    ):
        """POST /jobs/{id}/retry as viewer returns 403."""
        resp = await client.post(
            f"/jobs/{uuid.uuid4()}/retry", headers=viewer_auth_header
        )
        assert resp.status_code == 403

    async def test_cross_user_retry_denial_emits_safe_telemetry(
        self,
        client: AsyncClient,
        editor_auth_header: dict,
        test_db_session,
    ):
        """Manual cross-user retry checks share permission-denial telemetry."""
        from unittest.mock import patch

        admin_id = await get_user_id(test_db_session, "admin")
        job = await _create_job(
            test_db_session,
            created_by=admin_id,
            status="failed",
            source_url="https://example.com/FeatureServer/0",
            error_message="Transient worker failure",
        )

        with patch(
            "app.modules.auth.dependencies.log_permission_denial"
        ) as denial_telemetry:
            response = await client.post(
                f"/jobs/{job.id}/retry", headers=editor_auth_header
            )

        assert response.status_code == 404
        assert response.json()["detail"] == "Job not found"
        denial_telemetry.assert_called_once()
        assert denial_telemetry.call_args.args[2] == "manage_users"
        assert denial_telemetry.call_args.kwargs == {"resource_type": "ingest_job"}

    async def test_retry_failed_job_missing_file(
        self, client: AsyncClient, admin_auth_header: dict, test_db_session
    ):
        """POST /jobs/{id}/retry on failed job with missing staging file returns 400."""
        admin_id = await get_user_id(test_db_session, "admin")
        job = await _create_job(
            test_db_session,
            created_by=admin_id,
            status="failed",
            file_path="/nonexistent/path/test.geojson",
            error_message="Original failure",
        )

        resp = await client.post(f"/jobs/{job.id}/retry", headers=admin_auth_header)
        assert resp.status_code == 400
        assert "Staging file" in resp.json()["detail"]

    async def test_retry_failed_s3_job_uses_storage_provider(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session,
        monkeypatch,
    ):
        """A retained object-store key is replayable even though it is not local."""
        from unittest.mock import AsyncMock, MagicMock

        admin_id = await get_user_id(test_db_session, "admin")
        job = await _create_job(
            test_db_session,
            created_by=admin_id,
            status="failed",
            file_path=f"staging/{uuid.uuid4()}/roads.geojson",
            error_message="Transient worker failure",
        )
        storage = MagicMock()
        storage.exists = AsyncMock(return_value=True)
        queued = AsyncMock()
        monkeypatch.setattr("app.platform.storage.get_storage", lambda: storage)
        monkeypatch.setattr("app.platform.jobs.router.queue_ingest_job", queued)

        resp = await client.post(f"/jobs/{job.id}/retry", headers=admin_auth_header)

        assert resp.status_code == 202, resp.text
        storage.exists.assert_awaited_once_with(job.file_path)
        queued.assert_awaited_once()

        audit_resp = await client.get(
            "/admin/audit-logs/",
            params={"action": "job.retry", "resource_id": str(job.id)},
            headers=admin_auth_header,
        )
        assert audit_resp.status_code == 200
        audit = audit_resp.json()["logs"][0]
        assert audit["resource_id"] == str(job.id)
        assert (
            audit["details"]["previous_attempt_id"]
            != audit["details"]["next_attempt_id"]
        )
        assert audit["details"]["cross_user"] is False
        assert audit["ip_address"] is not None

    async def test_retry_legacy_null_attempt_and_deleted_owner_audit_as_json_null(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session,
        tmp_path,
        monkeypatch,
    ):
        """Legacy nullable identifiers remain machine-readable in retry audits."""
        from unittest.mock import AsyncMock

        admin_id = await get_user_id(test_db_session, "admin")
        staged_file = tmp_path / "legacy-retry.geojson"
        staged_file.write_text("{}")
        job = await _create_job(
            test_db_session,
            created_by=admin_id,
            status="failed",
            file_path=str(staged_file),
            error_message="Legacy worker failure",
        )
        job.created_by = None
        job.attempt_id = None
        await test_db_session.commit()

        queued = AsyncMock()
        monkeypatch.setattr("app.platform.jobs.router.queue_ingest_job", queued)

        response = await client.post(f"/jobs/{job.id}/retry", headers=admin_auth_header)

        assert response.status_code == 202, response.text
        audit_resp = await client.get(
            "/admin/audit-logs/",
            params={"action": "job.retry", "resource_id": str(job.id)},
            headers=admin_auth_header,
        )
        details = audit_resp.json()["logs"][0]["details"]
        assert details["job_owner_id"] is None
        assert details["previous_attempt_id"] is None
        assert details["next_attempt_id"] is not None
        assert details["next_attempt_id"] != "None"
        queued.assert_awaited_once()

    async def _failed_job_with_staging_table(
        self, session, tmp_path
    ) -> tuple[IngestJob, str]:
        from app.platform.jobs.heartbeat import attempt_scoped_staging_table

        admin_id = await get_user_id(session, "admin")
        staged_file = tmp_path / "staged-retry.geojson"
        staged_file.write_text("{}")
        job = await _create_job(
            session,
            created_by=admin_id,
            status="failed",
            file_path=str(staged_file),
            error_message="Worker failure",
        )
        staging = attempt_scoped_staging_table(
            f"retry_{uuid.uuid4().hex[:8]}", job.attempt_id
        )
        await session.execute(text(f'CREATE TABLE data."{staging}" (gid int)'))
        await session.commit()
        return job, staging

    async def _table_exists(self, session, name: str) -> bool:
        found = await session.scalar(
            text("SELECT to_regclass(:name)"), {"name": f'data."{name}"'}
        )
        await session.commit()
        return found is not None

    async def test_retry_drops_the_failed_attempts_staging_table(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session,
        tmp_path,
        monkeypatch,
    ):
        """A retry drops the staging table its failed attempt left, then re-queues."""
        job, staging = await self._failed_job_with_staging_table(
            test_db_session, tmp_path
        )
        queued = AsyncMock()
        monkeypatch.setattr("app.platform.jobs.router.queue_ingest_job", queued)

        resp = await client.post(f"/jobs/{job.id}/retry", headers=admin_auth_header)

        assert resp.status_code == 202, resp.text
        assert not await self._table_exists(test_db_session, staging)
        queued.assert_awaited_once()

    async def test_retry_refuses_while_the_staging_table_cannot_be_dropped(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session,
        tmp_path,
        monkeypatch,
    ):
        """A staging table a view depends on is kept, and the retry answers 409 and logs it."""
        import structlog

        job, staging = await self._failed_job_with_staging_table(
            test_db_session, tmp_path
        )
        attempt = job.attempt_id
        view = f"view_{uuid.uuid4().hex[:8]}"
        await test_db_session.execute(
            text(f'CREATE VIEW data."{view}" AS SELECT gid FROM data."{staging}"')
        )
        await test_db_session.commit()
        queued = AsyncMock()
        monkeypatch.setattr("app.platform.jobs.router.queue_ingest_job", queued)

        try:
            with structlog.testing.capture_logs() as captured:
                resp = await client.post(
                    f"/jobs/{job.id}/retry", headers=admin_auth_header
                )
            await test_db_session.refresh(job)
            assert resp.status_code == 409, resp.text
            assert (job.status, job.attempt_id) == ("failed", attempt)
            assert await self._table_exists(test_db_session, staging)
            queued.assert_not_awaited()
            warnings = [
                entry
                for entry in captured
                if entry["log_level"] == "warning" and entry.get("table") == staging
            ]
            assert warnings and warnings[0]["job_id"] == str(job.id)
        finally:
            await test_db_session.execute(text(f'DROP TABLE data."{staging}" CASCADE'))
            await test_db_session.commit()

    async def test_retry_of_a_job_purged_mid_request_is_not_found(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session,
        tmp_path,
        monkeypatch,
    ):
        """A job deleted before the retry locks it answers 404."""
        from sqlalchemy import delete

        job, staging = await self._failed_job_with_staging_table(
            test_db_session, tmp_path
        )
        job_id = job.id

        async def _purge(*_args, **_kwargs):
            await test_db_session.execute(
                delete(IngestJob).where(IngestJob.id == job_id)
            )
            await test_db_session.commit()

        monkeypatch.setattr(
            "app.modules.quota.service.check_dataset_count_quota", _purge
        )
        try:
            resp = await client.post(f"/jobs/{job_id}/retry", headers=admin_auth_header)
            assert resp.status_code == 404, resp.text
            assert resp.json()["detail"] == "Job not found"
        finally:
            await test_db_session.execute(text(f'DROP TABLE data."{staging}"'))
            await test_db_session.commit()

    async def test_authenticated_service_job_requires_fresh_credentials(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session,
        monkeypatch,
    ):
        """Request-only service tokens are never silently replaced by anonymous retry."""
        from unittest.mock import AsyncMock

        admin_id = await get_user_id(test_db_session, "admin")
        job = await _create_job(
            test_db_session,
            created_by=admin_id,
            status="failed",
            source_url="https://example.com/FeatureServer/0",
            error_message="Authentication failed",
            user_metadata={"service_auth_required": True},
        )
        queued = AsyncMock()
        monkeypatch.setattr("app.platform.jobs.router.queue_ingest_job", queued)

        status_resp = await client.get(f"/jobs/{job.id}", headers=admin_auth_header)
        retry_resp = await client.post(
            f"/jobs/{job.id}/retry", headers=admin_auth_header
        )

        assert status_resp.status_code == 200
        assert status_resp.json()["can_retry"] is False
        assert "fresh credentials" in status_resp.json()["retry_reason"]
        assert retry_resp.status_code == 409
        assert "fresh credentials" in retry_resp.json()["detail"]
        queued.assert_not_awaited()

    async def test_failed_reupload_is_not_requeued_as_ordinary_ingest(
        self,
        client: AsyncClient,
        admin_auth_header: dict,
        test_db_session,
        monkeypatch,
    ):
        from unittest.mock import AsyncMock

        admin_id = await get_user_id(test_db_session, "admin")
        job = await _create_job(
            test_db_session,
            created_by=admin_id,
            status="failed",
            file_path="/tmp/replacement.geojson",
            user_metadata={"reupload": True, "dataset_id": str(uuid.uuid4())},
        )
        queued = AsyncMock()
        monkeypatch.setattr("app.platform.jobs.router.queue_ingest_job", queued)

        status_resp = await client.get(f"/jobs/{job.id}", headers=admin_auth_header)
        retry_resp = await client.post(
            f"/jobs/{job.id}/retry", headers=admin_auth_header
        )

        assert status_resp.status_code == 200
        assert status_resp.json()["can_retry"] is False
        assert "Start the reupload again" in status_resp.json()["retry_reason"]
        assert retry_resp.status_code == 400
        queued.assert_not_awaited()


# ---------------------------------------------------------------------------
# Cleanup stale jobs
# ---------------------------------------------------------------------------


class TestCleanupStaleJobs:
    async def test_cleanup_requires_admin(
        self, client: AsyncClient, editor_auth_header: dict
    ):
        """POST /jobs/cleanup/stale/ as editor returns 403."""
        resp = await client.post("/jobs/cleanup/stale/", headers=editor_auth_header)
        assert resp.status_code == 403

    async def test_cleanup_unauthenticated(self, client: AsyncClient):
        """POST /jobs/cleanup/stale/ without auth returns 401."""
        resp = await client.post("/jobs/cleanup/stale/")
        assert resp.status_code == 401

    async def test_cleanup_reconciles_orphaned_quicklooks(
        self, client: AsyncClient, admin_auth_header: dict
    ):
        """An operator's immediate cleanup also reaps unreferenced quicklook images."""
        with patch(
            "app.platform.jobs.router.reconcile_orphaned_quicklooks",
            new_callable=AsyncMock,
        ) as reconcile:
            resp = await client.post("/jobs/cleanup/stale/", headers=admin_auth_header)

        assert resp.status_code == 200
        reconcile.assert_awaited_once()

    async def test_cleanup_returns_counts(
        self, client: AsyncClient, admin_auth_header: dict
    ):
        """POST /jobs/cleanup/stale/ returns cleanup counts."""
        resp = await client.post("/jobs/cleanup/stale/", headers=admin_auth_header)
        assert resp.status_code == 200
        data = resp.json()
        expected_counts = {
            "pending_failed",
            "running_failed",
            "total_cleaned",
            "vrt_assets_recovered",
            "vrt_generations_failed",
            "terminal_jobs_purged",
            "staged_paths_considered",
            "local_files_reaped",
            "storage_objects_reaped",
            "staged_paths_skipped",
            "staged_cleanup_failures",
            "total_affected",
        }
        assert expected_counts <= data.keys()
        assert data["total_cleaned"] == (
            data["pending_failed"] + data["running_failed"]
        )

        audit_resp = await client.get(
            "/admin/audit-logs/",
            params={"action": "job.cleanup_stale"},
            headers=admin_auth_header,
        )
        assert audit_resp.status_code == 200
        audits = audit_resp.json()["logs"]
        completed = next(
            audit for audit in audits if audit["details"].get("outcome") == "completed"
        )
        operation_id = completed["details"]["operation_id"]
        details = dict(completed["details"])
        # The audit detail carries one count the published response
        # model does not. `pending_cancelled` reaches this JSONB blob (and the
        # multi-tenant fleet totals) so an operator can see that a pass settled
        # abandoned uploads rather than failing anything; StaleCleanupResponse
        # has no such field and pydantic drops it on the way out. Popped here so
        # the exact-shape assertion below still refuses any OTHER new key.
        assert isinstance(details.pop("pending_cancelled"), int)
        assert details == {
            "operation_id": operation_id,
            "outcome": "completed",
            **{key: data[key] for key in expected_counts},
        }
        requested = next(
            audit
            for audit in audits
            if audit["details"].get("operation_id") == operation_id
            and audit["details"].get("outcome") == "requested"
        )
        assert requested["details"] == {
            "operation_id": operation_id,
            "outcome": "requested",
        }
        assert completed["resource_id"] == requested["resource_id"]
        assert completed["resource_id"] == operation_id
        assert completed["ip_address"] is not None
        assert requested["ip_address"] is not None

    async def test_cleanup_commit_failure_preserves_requested_and_records_safe_failure(
        self, monkeypatch
    ):
        """A failed DB commit never starts irreversible staging cleanup."""
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from fastapi import HTTPException

        import app.modules.audit.service as audit_service
        import app.platform.jobs.router as jobs_router
        from app.platform.jobs.router import StaleCleanupOutcome

        secret_path = "/tmp/private/tenant-secret-upload.geojson"

        class RecordingSession:
            def __init__(self):
                self.pending = []
                self.committed = []
                self.commit_count = 0

            async def commit(self):
                self.commit_count += 1
                if self.commit_count == 2:
                    raise RuntimeError(f"commit failed after deleting {secret_path}")
                self.committed.extend(self.pending)
                self.pending.clear()

            async def rollback(self):
                self.pending.clear()

        db = RecordingSession()
        durable_events = []

        async def record_audit(_db, event):
            _db.pending.append(event)

        async def record_durable(event):
            durable_events.append(event)

        outcome = StaleCleanupOutcome(
            pending_failed=1,
            running_failed=0,
            vrt_assets_recovered=0,
            vrt_generations_failed=0,
            terminal_jobs_purged=1,
            staged_paths_considered=1,
            local_files_reaped=1,
            storage_objects_reaped=0,
            staged_paths_skipped=0,
            staged_cleanup_failures=0,
        )
        cleanup = AsyncMock(return_value=outcome)
        reap = AsyncMock(return_value=outcome)
        monkeypatch.setattr(audit_service, "audit_emit", record_audit)
        monkeypatch.setattr(audit_service, "audit_emit_durable", record_durable)
        monkeypatch.setattr(jobs_router, "fail_stale_jobs", cleanup)
        monkeypatch.setattr(jobs_router, "_reap_committed_staged_paths", reap)
        # The post-expiry staging sweep runs beside the
        # reaper on this path; stub it out so the fake session is not queried.
        monkeypatch.setattr(
            jobs_router,
            "_sweep_expired_presigned_staging",
            AsyncMock(return_value=outcome),
        )
        error_logs = []
        monkeypatch.setattr(
            jobs_router.log,
            "error",
            lambda *_args, **kwargs: error_logs.append(kwargs),
        )

        request = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"))
        user = SimpleNamespace(id=uuid.uuid4())

        with pytest.raises(HTTPException) as exc_info:
            await jobs_router.cleanup_stale_jobs(request, user, db)

        assert exc_info.value.status_code == 500
        cleanup.assert_awaited_once_with(db, commit=False, detailed=True)
        reap.assert_not_awaited()
        assert [event.details["outcome"] for event in db.committed] == ["requested"]
        assert [event.details["outcome"] for event in durable_events] == ["failed"]
        recorded_events = [*db.committed, *durable_events]
        operation_ids = {event.details["operation_id"] for event in recorded_events}
        assert len(operation_ids) == 1
        assert len({event.resource_id for event in recorded_events}) == 1
        recorded = repr([event.details for event in recorded_events])
        assert secret_path not in recorded
        assert "tenant-secret" not in recorded
        assert durable_events[-1].details["error_code"] == "cleanup_failed"
        assert error_logs == [
            {
                "operation_id": next(iter(operation_ids)),
                "user_id": str(user.id),
                "error_type": "RuntimeError",
            }
        ]
        assert secret_path not in repr(error_logs)

    async def test_completion_audit_failure_does_not_fail_completed_cleanup(
        self, monkeypatch
    ):
        """A terminal telemetry outage cannot make a committed cleanup retryable."""
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        import app.modules.audit.service as audit_service
        import app.platform.jobs.router as jobs_router
        from app.platform.jobs.router import StaleCleanupOutcome

        class RecordingSession:
            def __init__(self):
                self.pending = []
                self.committed = []

            async def commit(self):
                self.committed.extend(self.pending)
                self.pending.clear()

            async def rollback(self):
                self.pending.clear()

        async def record_audit(db, event):
            db.pending.append(event)

        fail_durable = AsyncMock(side_effect=RuntimeError("audit database unavailable"))

        outcome = StaleCleanupOutcome(
            pending_failed=1,
            running_failed=0,
            vrt_assets_recovered=0,
            vrt_generations_failed=0,
            terminal_jobs_purged=0,
            staged_paths_considered=1,
            local_files_reaped=1,
            storage_objects_reaped=0,
            staged_paths_skipped=0,
            staged_cleanup_failures=0,
        )
        cleanup = AsyncMock(return_value=outcome)
        reap = AsyncMock(return_value=outcome)
        monkeypatch.setattr(audit_service, "audit_emit", record_audit)
        monkeypatch.setattr(audit_service, "audit_emit_durable", fail_durable)
        monkeypatch.setattr(jobs_router, "fail_stale_jobs", cleanup)
        monkeypatch.setattr(jobs_router, "_reap_committed_staged_paths", reap)
        # Post-commit cleanup can touch storage and open sessions outside the fake.
        monkeypatch.setattr(
            jobs_router,
            "_sweep_expired_presigned_staging",
            AsyncMock(return_value=outcome),
        )
        monkeypatch.setattr(
            jobs_router, "reconcile_orphaned_staging_objects", AsyncMock()
        )
        monkeypatch.setattr(jobs_router, "reconcile_orphaned_originals", AsyncMock())
        monkeypatch.setattr(jobs_router, "reconcile_orphaned_quicklooks", AsyncMock())
        monkeypatch.setattr(
            "app.processing.ingest.publish_followups.run_owed_publish_followups",
            AsyncMock(return_value=0),
        )
        monkeypatch.setattr(
            "app.processing.raster.vrt_members.reclaim_retained_cogs",
            AsyncMock(return_value=0),
        )
        error_logs = []
        monkeypatch.setattr(
            jobs_router.log,
            "error",
            lambda *_args, **kwargs: error_logs.append(kwargs),
        )

        db = RecordingSession()
        request = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"))
        user = SimpleNamespace(id=uuid.uuid4())

        result = await jobs_router.cleanup_stale_jobs(request, user, db)

        assert result.total_cleaned == 1
        cleanup.assert_awaited_once_with(db, commit=False, detailed=True)
        reap.assert_awaited_once_with(outcome)
        fail_durable.assert_awaited_once()
        assert fail_durable.await_args.args[0].details["outcome"] == "completed"
        assert [event.details["outcome"] for event in db.committed] == [
            "requested",
            "database_committed",
        ]
        assert error_logs == [
            {
                "operation_id": db.committed[0].details["operation_id"],
                "user_id": str(user.id),
                "error_type": "RuntimeError",
            }
        ]
