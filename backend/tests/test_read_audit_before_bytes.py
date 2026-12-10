"""An audited download or export has its audit row committed before the
first byte of the body is sent."""

from __future__ import annotations

import pytest
import sqlalchemy
from sqlalchemy import text
from sqlalchemy.pool import NullPool

from app.core.config import settings
from tests.factories import get_user_id
from tests.test_cog_download_access import _COG_BYTES, _raster_dataset_with_bytes

pytestmark = pytest.mark.anyio


@pytest.fixture
def reader():
    engine = sqlalchemy.create_engine(
        settings.test_database_url_sync, poolclass=NullPool
    )
    yield engine
    engine.dispose()


def _audit_rows(reader, action: str, resource_id=None) -> int:
    with reader.connect() as conn:
        return conn.execute(
            text(
                "SELECT count(*) FROM catalog.audit_logs WHERE action = :a "
                "AND (CAST(:r AS uuid) IS NULL OR resource_id = CAST(:r AS uuid))"
            ),
            {"a": action, "r": str(resource_id) if resource_id else None},
        ).scalar()


async def test_a_cog_download_is_audited_before_its_bytes(
    client, test_db_session, reader, monkeypatch
):
    from app.modules.catalog.datasets.api import router_export

    dataset = await _raster_dataset_with_bytes(
        test_db_session,
        visibility="public",
        record_status="published",
        created_by=await get_user_id(test_db_session, "admin"),
    )
    serve = router_export.serve_stored_bytes
    rows_when_served: list[int] = []

    async def serve_after_counting(*args, **kwargs):
        rows_when_served.append(_audit_rows(reader, "dataset.download_cog", dataset.id))
        return await serve(*args, **kwargs)

    monkeypatch.setattr(router_export, "serve_stored_bytes", serve_after_counting)
    response = await client.get(f"/datasets/{dataset.id}/download/cog")

    assert response.status_code == 200, response.text
    assert response.content == _COG_BYTES
    assert rows_when_served == [1]


async def test_a_users_export_is_audited_before_its_bytes(
    client, admin_auth_header, reader, monkeypatch
):
    from app.modules.admin import router as admin_router

    before = _audit_rows(reader, "user.export")
    response_class = admin_router.StreamingResponse
    rows_when_sent: list[int] = []

    class CountingResponse(response_class):
        async def __call__(self, scope, receive, send):
            rows_when_sent.append(_audit_rows(reader, "user.export"))
            await super().__call__(scope, receive, send)

    monkeypatch.setattr(admin_router, "StreamingResponse", CountingResponse)
    response = await client.get("/admin/users/export.csv", headers=admin_auth_header)

    assert response.status_code == 200, response.text
    assert rows_when_sent and rows_when_sent[0] > before
