"""A refused raster delete names only the mosaics the caller can read and counts the rest."""

import uuid
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from httpx import AsyncClient

from app.modules.catalog.datasets.domain.service import DependentVrtError
from app.processing.raster.models import VrtSourceLink
from tests.factories import create_dataset, create_user, get_user_id

pytestmark = pytest.mark.anyio


async def _source_with_mosaics(client, admin_auth_header, session):
    owner_headers, owner_id = await create_user(client, admin_auth_header, "editor")
    admin_id = await get_user_id(session, "admin")
    source = await create_dataset(
        session,
        created_by=uuid.UUID(str(owner_id)),
        name=f"Source {uuid.uuid4().hex[:6]}",
        record_type="raster_dataset",
    )
    shown = await create_dataset(
        session,
        created_by=admin_id,
        name="Open mosaic",
        record_type="vrt_dataset",
    )
    hidden = [
        await create_dataset(
            session,
            created_by=admin_id,
            name=f"Secret mosaic {n}",
            record_type="vrt_dataset",
            visibility="private",
        )
        for n in range(2)
    ]
    for vrt in [shown, *hidden]:
        session.add(VrtSourceLink(vrt_dataset_id=vrt.id, source_dataset_id=source.id))
    await session.commit()
    return owner_headers, source, shown, hidden


async def test_single_delete_names_only_readable_mosaics(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    owner_headers, source, shown, hidden = await _source_with_mosaics(
        client, admin_auth_header, test_db_session
    )

    resp = await client.request(
        "DELETE",
        f"/datasets/{source.id}",
        json={"confirm_title": source.record.title},
        headers=owner_headers,
    )

    assert resp.status_code == 409, resp.text
    detail = resp.json()["detail"]
    assert detail["dependent_vrts"] == [
        {"vrt_dataset_id": str(shown.id), "vrt_dataset_title": "Open mosaic"}
    ]
    assert detail["hidden_vrt_count"] == 2
    assert detail["message"] == (
        "Cannot delete: this dataset is used as a source in 3 virtual raster(s): "
        "Open mosaic and 2 others you can't see"
    )
    for vrt in hidden:
        assert str(vrt.id) not in resp.text
        assert vrt.record.title not in resp.text

    # An admin can read every mosaic, so every one is named.
    resp = await client.request(
        "DELETE",
        f"/datasets/{source.id}",
        json={"confirm_title": source.record.title},
        headers=admin_auth_header,
    )
    assert resp.status_code == 409, resp.text
    detail = resp.json()["detail"]
    assert len(detail["dependent_vrts"]) == 3
    assert detail["hidden_vrt_count"] == 0


async def test_bulk_delete_names_only_readable_mosaics(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    owner_headers, source, _shown, hidden = await _source_with_mosaics(
        client, admin_auth_header, test_db_session
    )

    resp = await client.post(
        "/datasets/bulk-delete/",
        json={
            "datasets": [
                {"dataset_id": str(source.id), "confirm_title": source.record.title}
            ]
        },
        headers=owner_headers,
    )

    assert resp.status_code == 200, resp.text
    [item] = resp.json()["results"]
    assert item["status"] == "error"
    assert item["detail"] == (
        "Cannot delete: this dataset is used as a source in 3 virtual raster(s): "
        "Open mosaic and 2 others you can't see"
    )
    for vrt in hidden:
        assert vrt.record.title not in resp.text


async def test_bulk_delete_keeps_going_when_naming_the_mosaics_fails(
    client: AsyncClient, admin_auth_header: dict, test_db_session, monkeypatch
):
    owner_headers, source, _shown, hidden = await _source_with_mosaics(
        client, admin_auth_header, test_db_session
    )
    owner_id = source.record.created_by
    before, after = [
        await create_dataset(
            test_db_session,
            created_by=owner_id,
            name=f"Lone raster {uuid.uuid4().hex[:6]}",
            record_type="raster_dataset",
        )
        for _ in range(2)
    ]
    await test_db_session.commit()

    def failing_filter(stmt, *_args):
        return stmt.where(sa.text("1 / 0 = 1"))

    monkeypatch.setattr(
        "app.modules.catalog.datasets.api.router.apply_visibility_filter",
        failing_filter,
    )
    resp = await client.post(
        "/datasets/bulk-delete/",
        json={
            "datasets": [
                {"dataset_id": str(d.id), "confirm_title": d.record.title}
                for d in (before, source, after)
            ]
        },
        headers=owner_headers,
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["deleted"] == 2
    refused = next(r for r in body["results"] if r["dataset_id"] == str(source.id))
    assert refused["detail"] == (
        "Cannot delete: this dataset is used as a source in 3 virtual raster(s): "
        "3 you can't see"
    )
    for vrt in hidden:
        assert vrt.record.title not in resp.text


async def test_single_delete_answers_409_when_naming_the_mosaics_fails(
    client: AsyncClient, admin_auth_header: dict, test_db_session, monkeypatch
):
    owner_headers, source, _shown, hidden = await _source_with_mosaics(
        client, admin_auth_header, test_db_session
    )

    def failing_filter(stmt, *_args):
        return stmt.where(sa.text("1 / 0 = 1"))

    monkeypatch.setattr(
        "app.modules.catalog.datasets.api.router.apply_visibility_filter",
        failing_filter,
    )
    resp = await client.request(
        "DELETE",
        f"/datasets/{source.id}",
        json={"confirm_title": source.record.title},
        headers=owner_headers,
    )

    assert resp.status_code == 409, resp.text
    detail = resp.json()["detail"]
    assert detail["dependent_vrts"] == []
    assert detail["hidden_vrt_count"] == 3
    for vrt in hidden:
        assert vrt.record.title not in resp.text


async def test_refusal_names_a_readable_mosaic_by_its_current_title(
    client: AsyncClient, admin_auth_header: dict, test_db_session, monkeypatch
):
    owner_headers, source, shown, _hidden = await _source_with_mosaics(
        client, admin_auth_header, test_db_session
    )
    # The refusal's own read saw the mosaic under a title it has since lost.
    stale = DependentVrtError(
        [{"vrt_dataset_id": str(shown.id), "vrt_dataset_title": "Old private title"}]
    )
    monkeypatch.setattr(
        "app.modules.catalog.datasets.api.router.delete_dataset",
        AsyncMock(side_effect=stale),
    )
    resp = await client.request(
        "DELETE",
        f"/datasets/{source.id}",
        json={"confirm_title": source.record.title},
        headers=owner_headers,
    )

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"]["dependent_vrts"] == [
        {"vrt_dataset_id": str(shown.id), "vrt_dataset_title": "Open mosaic"}
    ]
    assert "Old private title" not in resp.text
