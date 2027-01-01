"""Record sub-resource edit contracts.

Covers the update-path gaps the 2026-07-16 editing audit found:
- DistributionUpdate.url gets the same HTTP(S) validation as create.
- PATCH clears optional fields with an explicit null (dataset
  contract); non-nullable fields 422 instead of silently dropping the null.
- Sub-resource writes emit metadata.edit audit events into the backing
  dataset's history.
"""

from __future__ import annotations

import uuid

import pytest
from httpx import AsyncClient
from pydantic import ValidationError
from sqlalchemy import select

from app.modules.audit.models import AuditLog
from app.modules.catalog.datasets.domain.models import Record
from app.modules.catalog.records.schemas import DistributionCreate, DistributionUpdate
from tests.factories import create_dataset, get_user_id


async def _dataset_and_record(test_db_session, admin_id: uuid.UUID):
    ds = await create_dataset(
        test_db_session,
        created_by=admin_id,
        name=f"Subresource Edits {uuid.uuid4().hex[:6]}",
    )
    return ds.id, ds.record_id


async def _create_contact(client: AsyncClient, record_id, headers) -> str:
    resp = await client.post(
        f"/records/{record_id}/contacts/",
        json={
            "role": "pointOfContact",
            "name": "Jane Doe",
            "email": "jane@example.com",
            "organization": "Example Org",
        },
        headers=headers,
    )
    assert resp.status_code in (200, 201), resp.text
    return resp.json()["id"]


async def _create_distribution(client: AsyncClient, record_id, headers) -> str:
    resp = await client.post(
        f"/records/{record_id}/distributions/",
        json={
            "distribution_type": "download",
            "format": "GeoJSON",
            "url": "https://example.com/data.geojson",
            "title": "Download",
        },
        headers=headers,
    )
    assert resp.status_code in (200, 201), resp.text
    return resp.json()["id"]


@pytest.mark.parametrize("model", [DistributionCreate, DistributionUpdate])
@pytest.mark.parametrize("control", ["\n", "\r", "\t", "\x1b", "\x03", "\x7f", "\x85"])
@pytest.mark.parametrize("where", ["https://h.example/a{}b", "https://h.example/a{}"])
def test_distribution_url_with_a_control_character_is_refused(
    model, control, where
) -> None:
    fields = {"distribution_type": "download", "format": "GeoJSON"}
    with pytest.raises(ValidationError, match="must not contain control characters"):
        model(**fields, url=where.format(control))
    url = "https://h.example/caf\u00e9?q=a%0Ab"
    assert model(**fields, url=url).url == url


@pytest.mark.anyio
async def test_distribution_update_rejects_non_http_url(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    """The update path validates URLs like the create path."""
    admin_id = await get_user_id(test_db_session, "admin")
    _, record_id = await _dataset_and_record(test_db_session, admin_id)
    dist_id = await _create_distribution(client, record_id, admin_auth_header)

    resp = await client.patch(
        f"/records/{record_id}/distributions/{dist_id}/",
        json={"url": "javascript:alert(1)"},
        headers=admin_auth_header,
    )
    assert resp.status_code == 422, resp.text

    resp = await client.patch(
        f"/records/{record_id}/distributions/{dist_id}/",
        json={"url": "https://example.com/updated.geojson"},
        headers=admin_auth_header,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["url"] == "https://example.com/updated.geojson"


@pytest.mark.anyio
async def test_contact_patch_clears_optional_field_with_null(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    """An explicit null clears optional fields; it used to be
    silently dropped by double exclude_none."""
    admin_id = await get_user_id(test_db_session, "admin")
    _, record_id = await _dataset_and_record(test_db_session, admin_id)
    contact_id = await _create_contact(client, record_id, admin_auth_header)

    resp = await client.patch(
        f"/records/{record_id}/contacts/{contact_id}/",
        json={"email": None},
        headers=admin_auth_header,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["email"] is None

    # Omitted fields stay untouched.
    assert resp.json()["organization"] == "Example Org"


@pytest.mark.anyio
async def test_contact_patch_null_role_is_422(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    """Role is NOT NULL — explicit null is a 422, not a drop."""
    admin_id = await get_user_id(test_db_session, "admin")
    _, record_id = await _dataset_and_record(test_db_session, admin_id)
    contact_id = await _create_contact(client, record_id, admin_auth_header)

    resp = await client.patch(
        f"/records/{record_id}/contacts/{contact_id}/",
        json={"role": None},
        headers=admin_auth_header,
    )
    assert resp.status_code == 422, resp.text


@pytest.mark.anyio
async def test_distribution_patch_null_url_is_422(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    """The NOT NULL trio (type/format/url) rejects explicit null."""
    admin_id = await get_user_id(test_db_session, "admin")
    _, record_id = await _dataset_and_record(test_db_session, admin_id)
    dist_id = await _create_distribution(client, record_id, admin_auth_header)

    resp = await client.patch(
        f"/records/{record_id}/distributions/{dist_id}/",
        json={"url": None},
        headers=admin_auth_header,
    )
    assert resp.status_code == 422, resp.text

    # Optional field still clearable.
    resp = await client.patch(
        f"/records/{record_id}/distributions/{dist_id}/",
        json={"title": None},
        headers=admin_auth_header,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["title"] is None


@pytest.mark.anyio
async def test_subresource_write_appears_in_dataset_history(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    """Sub-resource writes emit metadata.edit audit events into
    the backing dataset's history like top-level metadata PATCHes do."""
    admin_id = await get_user_id(test_db_session, "admin")
    dataset_id, record_id = await _dataset_and_record(test_db_session, admin_id)

    resp = await client.post(
        f"/records/{record_id}/keywords/",
        json={"keyword": "audit-trail", "keyword_type": "theme"},
        headers=admin_auth_header,
    )
    assert resp.status_code in (200, 201), resp.text

    resp = await client.get(
        f"/datasets/{dataset_id}/history",
        headers=admin_auth_header,
    )
    assert resp.status_code == 200, resp.text
    keyword_events = [
        log
        for log in resp.json()["logs"]
        if log["action"] == "metadata.edit"
        and (log.get("details") or {}).get("resource") == "keyword"
    ]
    assert keyword_events, resp.json()["logs"]
    assert keyword_events[0]["details"]["op"] == "create"
    assert keyword_events[0]["details"]["keyword"] == "audit-trail"


@pytest.mark.anyio
async def test_the_audit_row_is_written_in_the_edits_transaction(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    admin_id = await get_user_id(test_db_session, "admin")
    dataset_id, record_id = await _dataset_and_record(test_db_session, admin_id)

    resp = await client.post(
        f"/records/{record_id}/keywords/",
        json={"keyword": "same-transaction", "keyword_type": "theme"},
        headers=admin_auth_header,
    )
    assert resp.status_code == 201, resp.text

    # created_at defaults to now(), the start of the audit row's transaction;
    # the record's trigger stamps updated_at with clock_timestamp() during the
    # edit. One transaction puts the first before the second, and an audit
    # row written after the edit committed would reverse them.
    edit_time = (
        select(Record.updated_at).where(Record.id == record_id).scalar_subquery()
    )
    audited_at, edited_at = (
        await test_db_session.execute(
            select(AuditLog.created_at, edit_time).where(
                AuditLog.action == "metadata.edit",
                AuditLog.resource_id == dataset_id,
                AuditLog.details["keyword"].astext == "same-transaction",
            )
        )
    ).one()
    assert audited_at < edited_at


@pytest.mark.anyio
async def test_an_error_escaping_the_audit_step_rolls_back_the_subresource_write(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    """The audit step runs before the commit, so an error that escapes it
    leaves no committed edit. ``audit_emit`` swallows a failing sink; the
    raise here stands for what it lets through, such as a lost connection."""
    from unittest.mock import AsyncMock, patch

    admin_id = await get_user_id(test_db_session, "admin")
    _, record_id = await _dataset_and_record(test_db_session, admin_id)

    with patch(
        "app.modules.catalog.records.router.audit_emit",
        new=AsyncMock(side_effect=RuntimeError("connection lost")),
    ):
        with pytest.raises(RuntimeError):
            await client.post(
                f"/records/{record_id}/keywords/",
                json={"keyword": "never-committed", "keyword_type": "theme"},
                headers=admin_auth_header,
            )

    resp = await client.get(
        f"/records/{record_id}/keywords/", headers=admin_auth_header
    )
    assert resp.status_code == 200, resp.text
    assert "never-committed" not in resp.text
