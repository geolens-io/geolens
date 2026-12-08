"""A dataset or map write naming a stale expected_updated_at is refused with 409."""

from __future__ import annotations

import asyncio
import time
import uuid
from urllib.parse import quote

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, text, update

from app.modules.audit.models import AuditLog
from app.modules.catalog.datasets.domain.models import (
    AttributeMetadata,
    Dataset,
    Record,
)
from app.modules.catalog.maps.models import Map
from tests.factories import (
    create_dataset as _create_dataset,
    create_map_via_api,
    create_user,
    get_user_id,
)


async def _dataset(client: AsyncClient, headers: dict, test_db_session) -> tuple:
    admin_id = await get_user_id(test_db_session, "admin")
    dataset = await _create_dataset(test_db_session, created_by=admin_id)
    read = await client.get(f"/datasets/{dataset.id}", headers=headers)
    assert read.status_code == 200, read.text
    return dataset, read.json()["updated_at"]


async def test_a_write_naming_the_current_version_is_applied(
    client: AsyncClient, admin_auth_header: dict, test_db_session
) -> None:
    dataset, updated_at = await _dataset(client, admin_auth_header, test_db_session)

    resp = await client.patch(
        f"/datasets/{dataset.id}",
        json={"summary": "Written", "expected_updated_at": updated_at},
        headers=admin_auth_header,
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["summary"] == "Written"


async def test_a_write_naming_an_older_version_is_refused(
    client: AsyncClient, admin_auth_header: dict, test_db_session
) -> None:
    dataset, updated_at = await _dataset(client, admin_auth_header, test_db_session)
    edit = await client.patch(
        f"/datasets/{dataset.id}",
        json={"summary": "Edited in GeoLens"},
        headers=admin_auth_header,
    )
    assert edit.status_code == 200, edit.text

    resp = await client.patch(
        f"/datasets/{dataset.id}",
        json={"summary": "From the portal", "expected_updated_at": updated_at},
        headers=admin_auth_header,
    )

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"]["code"] == "stale_write"
    after = await client.get(f"/datasets/{dataset.id}", headers=admin_auth_header)
    assert after.json()["summary"] == "Edited in GeoLens"


async def test_a_dataset_row_field_edit_by_the_last_editor_moves_the_version(
    client: AsyncClient, admin_auth_header: dict, test_db_session
) -> None:
    dataset, _ = await _dataset(client, admin_auth_header, test_db_session)
    first = await client.patch(
        f"/datasets/{dataset.id}",
        json={"quality_statement": "zero"},
        headers=admin_auth_header,
    )
    assert first.status_code == 200, first.text
    updated_at = first.json()["updated_at"]

    for statement, expected in (("one", 200), ("two", 409)):
        edit = await client.patch(
            f"/datasets/{dataset.id}",
            json={"quality_statement": statement, "expected_updated_at": updated_at},
            headers=admin_auth_header,
        )
        assert edit.status_code == expected, edit.text


async def test_a_patch_that_changes_nothing_leaves_the_version_alone(
    client: AsyncClient, admin_auth_header: dict, test_db_session
) -> None:
    dataset, _ = await _dataset(client, admin_auth_header, test_db_session)
    first = await client.patch(
        f"/datasets/{dataset.id}",
        json={"quality_statement": "same"},
        headers=admin_auth_header,
    )
    assert first.status_code == 200, first.text
    updated_at = first.json()["updated_at"]

    echo = await client.patch(
        f"/datasets/{dataset.id}",
        json={"quality_statement": "same", "expected_updated_at": updated_at},
        headers=admin_auth_header,
    )
    assert echo.status_code == 200, echo.text
    read = await client.get(f"/datasets/{dataset.id}", headers=admin_auth_header)
    assert read.json()["updated_at"] == updated_at

    other_tab = await client.patch(
        f"/datasets/{dataset.id}",
        json={"quality_statement": "other", "expected_updated_at": updated_at},
        headers=admin_auth_header,
    )
    assert other_tab.status_code == 200, other_tab.text


async def test_an_attribute_edit_waiting_on_the_catalog_lock_keeps_the_other_marker(
    client: AsyncClient, admin_auth_header: dict, test_db_session
) -> None:
    dataset, _ = await _dataset(client, admin_auth_header, test_db_session)
    attribute = AttributeMetadata(
        dataset_id=dataset.id, field_name="depth", data_type="integer"
    )
    test_db_session.add(attribute)
    await test_db_session.commit()
    attribute_id = attribute.id
    record_id = dataset.record_id

    await test_db_session.execute(
        update(Record).where(Record.id == record_id).values(title="held")
    )
    write = asyncio.create_task(
        client.patch(
            f"/datasets/{dataset.id}/attributes/{attribute_id}",
            json={"units": "m"},
            headers=admin_auth_header,
        )
    )
    try:
        await _wait_for_a_blocked_writer(test_db_session)
        await test_db_session.execute(
            update(AttributeMetadata)
            .where(AttributeMetadata.id == attribute_id)
            .values(title="Depth", user_modified_fields=["title"])
        )
        await test_db_session.commit()
    finally:
        await test_db_session.rollback()
    resp = await asyncio.wait_for(write, timeout=20)

    assert resp.status_code == 200, resp.text
    assert resp.json()["title"] == "Depth"
    assert sorted(resp.json()["user_modified_fields"]) == ["title", "units"]


async def test_a_patch_repeating_a_stale_value_waits_for_the_lock_and_writes(
    client: AsyncClient, admin_auth_header: dict, test_db_session
) -> None:
    dataset, _ = await _dataset(client, admin_auth_header, test_db_session)
    await test_db_session.execute(
        update(Dataset).where(Dataset.id == dataset.id).values(quality_statement="A")
    )
    await test_db_session.commit()

    await test_db_session.execute(
        update(Dataset).where(Dataset.id == dataset.id).values(quality_statement="B")
    )
    write = asyncio.create_task(
        client.patch(
            f"/datasets/{dataset.id}",
            json={"quality_statement": "A"},
            headers=admin_auth_header,
        )
    )
    try:
        await _wait_for_a_blocked_writer(test_db_session)
        await test_db_session.commit()
    finally:
        await test_db_session.rollback()
    resp = await asyncio.wait_for(write, timeout=20)

    assert resp.status_code == 200, resp.text
    read = await client.get(f"/datasets/{dataset.id}", headers=admin_auth_header)
    assert read.json()["quality_statement"] == "A"


async def test_a_write_without_an_expected_version_is_unconditional(
    client: AsyncClient, admin_auth_header: dict, test_db_session
) -> None:
    dataset, _ = await _dataset(client, admin_auth_header, test_db_session)
    await client.patch(
        f"/datasets/{dataset.id}",
        json={"summary": "Edited in GeoLens"},
        headers=admin_auth_header,
    )

    resp = await client.patch(
        f"/datasets/{dataset.id}",
        json={"summary": "Overwritten"},
        headers=admin_auth_header,
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["summary"] == "Overwritten"


async def test_the_expected_version_is_not_recorded_as_an_edit(
    client: AsyncClient, admin_auth_header: dict, test_db_session
) -> None:
    dataset, updated_at = await _dataset(client, admin_auth_header, test_db_session)

    resp = await client.patch(
        f"/datasets/{dataset.id}",
        json={"summary": "Written", "expected_updated_at": updated_at},
        headers=admin_auth_header,
    )

    assert resp.status_code == 200, resp.text
    details = (
        await test_db_session.execute(
            select(AuditLog.details).where(
                AuditLog.resource_id == dataset.id, AuditLog.action == "metadata.edit"
            )
        )
    ).scalar_one()
    assert details == {"summary": "Written"}


async def test_an_owner_transfer_naming_an_older_version_is_refused(
    client: AsyncClient, admin_auth_header: dict, test_db_session
) -> None:
    dataset, updated_at = await _dataset(client, admin_auth_header, test_db_session)
    _, target_id = await create_user(client, admin_auth_header, "editor")
    await client.patch(
        f"/datasets/{dataset.id}",
        json={"summary": "Edited in GeoLens"},
        headers=admin_auth_header,
    )

    resp = await client.patch(
        f"/datasets/{dataset.id}",
        json={"owner_id": target_id, "expected_updated_at": updated_at},
        headers=admin_auth_header,
    )

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"]["code"] == "stale_write"
    after = await client.get(f"/datasets/{dataset.id}", headers=admin_auth_header)
    assert after.json()["created_by"] != target_id


async def _map(client: AsyncClient, admin_auth_header: dict) -> tuple:
    owner_headers, owner_id = await create_user(client, admin_auth_header, "editor")
    _, target_id = await create_user(client, admin_auth_header, "editor")
    created = await create_map_via_api(client, owner_headers)
    return created, owner_headers, owner_id, target_id


async def test_a_map_transfer_naming_the_current_version_is_applied(
    client: AsyncClient, admin_auth_header: dict
) -> None:
    created, _, _, target_id = await _map(client, admin_auth_header)

    resp = await client.patch(
        f"/maps/{created['id']}",
        json={"owner_id": target_id, "expected_updated_at": created["updated_at"]},
        headers=admin_auth_header,
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["created_by"] == target_id


@pytest.mark.parametrize("expected", ["older", "absent"])
async def test_a_map_transfer_after_an_edit(
    client: AsyncClient, admin_auth_header: dict, expected: str
) -> None:
    created, owner_headers, owner_id, target_id = await _map(client, admin_auth_header)
    edit = await client.put(
        f"/maps/{created['id']}", json={"name": "Edited"}, headers=owner_headers
    )
    assert edit.status_code == 200, edit.text
    body = {"owner_id": target_id}
    if expected == "older":
        body["expected_updated_at"] = created["updated_at"]

    resp = await client.patch(
        f"/maps/{created['id']}", json=body, headers=admin_auth_header
    )

    if expected == "older":
        assert resp.status_code == 409, resp.text
        assert resp.json()["detail"]["code"] == "stale_write"
        after = await client.get(f"/maps/{created['id']}", headers=admin_auth_header)
        assert after.json()["created_by"] == owner_id
    else:
        assert resp.status_code == 200, resp.text
        assert resp.json()["created_by"] == target_id


async def _wait_for_a_blocked_writer(session) -> None:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        # The activity view is snapshotted once per transaction.
        await session.execute(text("SELECT pg_stat_clear_snapshot()"))
        blocked = (
            await session.execute(
                text(
                    "SELECT count(*) FROM pg_stat_activity"
                    " WHERE pg_backend_pid() = ANY(pg_blocking_pids(pid))"
                )
            )
        ).scalar_one()
        if blocked:
            return
        # test-wait: poll interval until the write waits on the locked row
        await asyncio.sleep(0.1)
    pytest.fail("the write never waited on the locked row")


async def _race(
    session, client: AsyncClient, path: str, body: dict, headers, row, method="PATCH"
):
    """Send the write while *session* holds an uncommitted edit of *row*, then
    commit the edit once the write waits on it."""
    model, row_id = row
    await session.execute(
        update(model)
        .where(model.id == row_id)
        .values(updated_at=func.clock_timestamp())
    )
    write = asyncio.create_task(
        client.request(method, path, json=body, headers=headers)
    )
    try:
        await _wait_for_a_blocked_writer(session)
        await session.commit()
    finally:
        await session.rollback()
    return await asyncio.wait_for(write, timeout=20)


async def test_an_edit_committed_while_a_dataset_write_waits_is_seen(
    client: AsyncClient, admin_auth_header: dict, test_db_session
) -> None:
    dataset, updated_at = await _dataset(client, admin_auth_header, test_db_session)

    resp = await _race(
        test_db_session,
        client,
        f"/datasets/{dataset.id}",
        {"summary": "Written", "expected_updated_at": updated_at},
        admin_auth_header,
        (Record, dataset.record_id),
    )

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"]["code"] == "stale_write"


async def test_an_edit_committed_while_a_map_transfer_waits_is_seen(
    client: AsyncClient, admin_auth_header: dict, test_db_session, monkeypatch
) -> None:
    monkeypatch.setattr(
        "app.modules.catalog.maps.service_layers._LAYER_LOCK_TIMEOUT", "30s"
    )
    created, _, owner_id, target_id = await _map(client, admin_auth_header)

    resp = await _race(
        test_db_session,
        client,
        f"/maps/{created['id']}",
        {"owner_id": target_id, "expected_updated_at": created["updated_at"]},
        admin_auth_header,
        (Map, uuid.UUID(created["id"])),
    )

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"]["code"] == "stale_write"
    after = await client.get(f"/maps/{created['id']}", headers=admin_auth_header)
    assert after.json()["created_by"] == owner_id


async def test_a_map_save_naming_the_current_version_is_applied(
    client: AsyncClient, admin_auth_header: dict, test_db_session
) -> None:
    created, owner_headers, _, _ = await _map(client, admin_auth_header)

    resp = await client.put(
        f"/maps/{created['id']}",
        json={"name": "Written", "expected_updated_at": created["updated_at"]},
        headers=owner_headers,
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["name"] == "Written"
    details = (
        await test_db_session.execute(
            select(AuditLog.details).where(
                AuditLog.resource_id == uuid.UUID(created["id"]),
                AuditLog.action == "map.update",
            )
        )
    ).scalar_one()
    assert details == {"changed_fields": ["name"]}


@pytest.mark.parametrize("expected", ["older", "absent"])
async def test_a_map_save_after_an_edit(
    client: AsyncClient, admin_auth_header: dict, expected: str
) -> None:
    created, owner_headers, _, _ = await _map(client, admin_auth_header)
    edit = await client.put(
        f"/maps/{created['id']}", json={"name": "Edited"}, headers=owner_headers
    )
    assert edit.status_code == 200, edit.text
    body = {"name": "From the portal", "layers": []}
    if expected == "older":
        body["expected_updated_at"] = created["updated_at"]

    resp = await client.put(
        f"/maps/{created['id']}", json=body, headers=admin_auth_header
    )

    after = await client.get(f"/maps/{created['id']}", headers=admin_auth_header)
    if expected == "older":
        assert resp.status_code == 409, resp.text
        assert resp.json()["detail"]["code"] == "stale_write"
        assert after.json()["name"] == "Edited"
    else:
        assert resp.status_code == 200, resp.text
        assert after.json()["name"] == "From the portal"


async def test_an_edit_committed_while_a_map_save_waits_is_seen(
    client: AsyncClient, admin_auth_header: dict, test_db_session, monkeypatch
) -> None:
    monkeypatch.setattr(
        "app.modules.catalog.maps.service_layers._LAYER_LOCK_TIMEOUT", "30s"
    )
    created, _, _, _ = await _map(client, admin_auth_header)

    resp = await _race(
        test_db_session,
        client,
        f"/maps/{created['id']}",
        {"name": "From the portal", "expected_updated_at": created["updated_at"]},
        admin_auth_header,
        (Map, uuid.UUID(created["id"])),
        method="PUT",
    )

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"]["code"] == "stale_write"
    after = await client.get(f"/maps/{created['id']}", headers=admin_auth_header)
    assert after.json()["name"] != "From the portal"


def _layer_request(
    map_id: str, layer_id: str, dataset_id, edit: str, expected: str | None = None
) -> tuple[str, str, dict]:
    """The method, path and body of one layer write, naming *expected* if set."""
    query = f"?expected_updated_at={quote(expected)}" if expected else ""
    sent = {"expected_updated_at": expected} if expected else {}
    if edit == "add":
        return "POST", f"/maps/{map_id}/layers{query}", {"dataset_id": dataset_id}
    if edit == "diff":
        body = {"updated": [{"id": layer_id, "opacity": 0.5}], **sent}
        return "PATCH", f"/maps/{map_id}/layers", body
    if edit == "remove":
        return "DELETE", f"/maps/{map_id}/layers/{layer_id}{query}", {}
    if edit == "bulk_remove":
        body = {"layer_ids": [layer_id], **sent}
        return "POST", f"/maps/{map_id}/layers/bulk-delete", body
    layers = [{"id": layer_id, "dataset_id": dataset_id, "opacity": 0.5}]
    return "PUT", f"/maps/{map_id}", {"layers": layers, **sent}


async def _layer_edit(
    client, headers, map_id: str, layer_id: str, dataset_id, edit, expected=None
):
    method, path, body = _layer_request(map_id, layer_id, dataset_id, edit, expected)
    return await client.request(method, path, json=body, headers=headers)


@pytest.mark.parametrize("edit", ["add", "diff", "remove", "bulk_remove", "replace"])
async def test_a_layer_only_edit_moves_the_map_version(
    client: AsyncClient, admin_auth_header: dict, test_db_session, edit: str
) -> None:
    admin_id = await get_user_id(test_db_session, "admin")
    dataset = await _create_dataset(test_db_session, created_by=admin_id)
    created = await create_map_via_api(client, admin_auth_header)
    map_id = created["id"]
    added = await client.post(
        f"/maps/{map_id}/layers",
        json={"dataset_id": str(dataset.id)},
        headers=admin_auth_header,
    )
    assert added.status_code == 201, added.text
    before = (await client.get(f"/maps/{map_id}", headers=admin_auth_header)).json()

    resp = await _layer_edit(
        client, admin_auth_header, map_id, added.json()["id"], str(dataset.id), edit
    )

    assert resp.status_code < 300, resp.text
    after = (await client.get(f"/maps/{map_id}", headers=admin_auth_header)).json()
    assert after["updated_at"] > before["updated_at"]
    stale = await client.put(
        f"/maps/{map_id}",
        json={"name": "From the portal", "expected_updated_at": before["updated_at"]},
        headers=admin_auth_header,
    )
    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"]["code"] == "stale_write"


_LAYER_WRITES = ["add", "diff", "remove", "bulk_remove"]


async def _map_with_a_layer(client: AsyncClient, headers: dict, test_db_session):
    admin_id = await get_user_id(test_db_session, "admin")
    dataset = await _create_dataset(test_db_session, created_by=admin_id)
    map_id = (await create_map_via_api(client, headers))["id"]
    added = await client.post(
        f"/maps/{map_id}/layers", json={"dataset_id": str(dataset.id)}, headers=headers
    )
    assert added.status_code == 201, added.text
    return map_id, added.json()["id"], str(dataset.id)


def _layers(detail: dict) -> list:
    return [(layer["id"], layer["opacity"]) for layer in detail["layers"]]


def _returned_version(resp, edit: str) -> str:
    if edit in ("add", "remove"):
        return resp.headers["X-GeoLens-Map-Updated-At"]
    return resp.json()["updated_at"]


@pytest.mark.parametrize("edit", _LAYER_WRITES)
@pytest.mark.parametrize("expected", ["current", "older", "absent"])
async def test_a_layer_write_honors_expected_updated_at(
    client: AsyncClient, admin_auth_header: dict, test_db_session, edit, expected
) -> None:
    map_id, layer_id, dataset_id = await _map_with_a_layer(
        client, admin_auth_header, test_db_session
    )
    older = (await client.get(f"/maps/{map_id}", headers=admin_auth_header)).json()
    renamed = await client.put(
        f"/maps/{map_id}", json={"name": "Edited"}, headers=admin_auth_header
    )
    assert renamed.status_code == 200, renamed.text
    current = renamed.json()
    sent = {"current": current, "older": older}.get(expected)

    resp = await _layer_edit(
        client,
        admin_auth_header,
        map_id,
        layer_id,
        dataset_id,
        edit,
        sent["updated_at"] if sent else None,
    )

    after = (await client.get(f"/maps/{map_id}", headers=admin_auth_header)).json()
    if expected == "older":
        assert resp.status_code == 409, resp.text
        assert resp.json()["detail"]["code"] == "stale_write"
        assert _layers(after) == _layers(current)
        assert after["updated_at"] == current["updated_at"]
    else:
        assert resp.status_code < 300, resp.text
        assert _layers(after) != _layers(current)
        # Spelled as the detail spells it, so clients can compare strings.
        assert _returned_version(resp, edit) == after["updated_at"]


@pytest.mark.parametrize("edit", _LAYER_WRITES)
async def test_an_edit_committed_while_a_layer_write_waits_is_seen(
    client: AsyncClient, admin_auth_header: dict, test_db_session, monkeypatch, edit
) -> None:
    monkeypatch.setattr(
        "app.modules.catalog.maps.service_layers._LAYER_LOCK_TIMEOUT", "30s"
    )
    map_id, layer_id, dataset_id = await _map_with_a_layer(
        client, admin_auth_header, test_db_session
    )
    current = (await client.get(f"/maps/{map_id}", headers=admin_auth_header)).json()
    method, path, body = _layer_request(
        map_id, layer_id, dataset_id, edit, current["updated_at"]
    )

    resp = await _race(
        test_db_session,
        client,
        path,
        body,
        admin_auth_header,
        (Map, uuid.UUID(map_id)),
        method=method,
    )

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"]["code"] == "stale_write"
    after = (await client.get(f"/maps/{map_id}", headers=admin_auth_header)).json()
    assert _layers(after) == _layers(current)


_TINY_PNG_DATA_URI = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


@pytest.mark.parametrize("endpoint", ["thumbnail", "og-image"])
@pytest.mark.parametrize("expected", ["current", "older", "absent"])
async def test_a_map_image_upload_honors_expected_updated_at(
    client: AsyncClient, admin_auth_header: dict, endpoint: str, expected: str
) -> None:
    created, owner_headers, _, _ = await _map(client, admin_auth_header)
    edit = await client.put(
        f"/maps/{created['id']}", json={"name": "Edited"}, headers=owner_headers
    )
    assert edit.status_code == 200, edit.text

    body: dict[str, str] = {"data_uri": _TINY_PNG_DATA_URI}
    if expected == "current":
        body["expected_updated_at"] = edit.json()["updated_at"]
    elif expected == "older":
        body["expected_updated_at"] = created["updated_at"]

    resp = await client.put(
        f"/maps/{created['id']}/{endpoint}/",
        json=body,
        headers=owner_headers,
    )

    if expected == "older":
        assert resp.status_code == 409, resp.text
        assert resp.json()["detail"]["code"] == "stale_write"
    else:
        assert resp.status_code == 204, resp.text


@pytest.mark.parametrize("endpoint", ["thumbnail", "og-image"])
async def test_a_map_image_upload_held_before_a_layer_move_is_refused_after(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session,
    monkeypatch,
    endpoint: str,
) -> None:
    """Hold an upload in flight while another writer moves the layer, then release it."""
    from app.platform.storage.provider import get_storage

    admin_id = await get_user_id(test_db_session, "admin")
    private_ds = await _create_dataset(
        test_db_session, created_by=admin_id, visibility="private"
    )
    public_ds = await _create_dataset(
        test_db_session, created_by=admin_id, visibility="public"
    )
    created = await create_map_via_api(client, admin_auth_header)
    map_id = created["id"]
    added = await client.post(
        f"/maps/{map_id}/layers",
        json={"dataset_id": str(private_ds.id)},
        headers=admin_auth_header,
    )
    assert added.status_code == 201, added.text
    layer_id = added.json()["id"]
    captured_at = (
        await client.get(f"/maps/{map_id}", headers=admin_auth_header)
    ).json()["updated_at"]

    storage = get_storage()
    real_put = storage.put
    upload_started = asyncio.Event()
    release_upload = asyncio.Event()

    async def held_put(key: str, data: bytes, *args, **kwargs):
        upload_started.set()
        await asyncio.wait_for(release_upload.wait(), timeout=20)
        return await real_put(key, data, *args, **kwargs)

    monkeypatch.setattr(storage, "put", held_put)

    upload_task = asyncio.create_task(
        client.put(
            f"/maps/{map_id}/{endpoint}/",
            json={"data_uri": _TINY_PNG_DATA_URI, "expected_updated_at": captured_at},
            headers=admin_auth_header,
        )
    )
    try:
        await asyncio.wait_for(upload_started.wait(), timeout=20)
        moved = await client.put(
            f"/maps/{map_id}",
            json={
                "layers": [{"id": layer_id, "dataset_id": str(public_ds.id)}],
                "visibility": "public",
            },
            headers=admin_auth_header,
        )
        assert moved.status_code == 200, moved.text
    finally:
        release_upload.set()

    resp = await asyncio.wait_for(upload_task, timeout=20)
    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"]["code"] == "stale_write"
    image = await client.get(f"/maps/{map_id}/{endpoint}/", headers=admin_auth_header)
    assert image.status_code == 404


def test_older_clients_still_decode_the_layer_add_and_bulk_delete_answers():
    """The add keeps its layer schema and the bulk delete's version is optional."""
    from app.api.main import app

    spec = app.openapi()
    add = spec["paths"]["/maps/{map_id}/layers"]["post"]["responses"]["201"]
    assert add["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/MapLayerResponse"
    }
    assert "X-GeoLens-Map-Updated-At" in add["headers"]
    bulk = spec["components"]["schemas"]["BulkDeleteLayersResponse"]
    assert "updated_at" not in bulk["required"]
