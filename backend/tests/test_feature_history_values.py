"""A feature edit's history entry keeps old and new values for the dataset's owner and admins only."""

import asyncio
import csv
import io
import json
import uuid
from datetime import datetime, timezone

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text
from structlog.testing import capture_logs

import app.core.db as db_module
from app.modules.audit.models import AuditLog
from app.modules.audit.schemas import AuditLogResponse
from app.modules.catalog.features.history_values import (
    ENTRY_CAP_BYTES,
    VALUE_CAP_BYTES,
    property_values_detail,
)
from app.modules.catalog.features.service import update_feature
from app.platform.audit import AuditEvent, report_audit_failure

from tests.conftest import _create_test_user
from tests.factories import create_dataset, get_user_id
from tests.lock_wait import await_lock_wait_query

POINT = {"type": "Point", "coordinates": [2.35, 48.85]}
COLUMNS = [
    {"name": "status", "type": "text"},
    {"name": "note", "type": "text"},
    {"name": "n", "type": "integer"},
    {"name": "big", "type": "bigint"},
    {"name": "amount", "type": "numeric"},
    {"name": "flag", "type": "boolean"},
    {"name": "day", "type": "date"},
]
EXACT_NUMERIC = "12345678901234567890.123456789"


async def _seed(session, owner_id) -> tuple[uuid.UUID, str, int]:
    """A public point dataset with one feature: status 'pending', an exact numeric."""
    table = f"histval_{uuid.uuid4().hex[:10]}"
    dataset = await create_dataset(
        session,
        created_by=owner_id,
        table_name=table,
        record_type="vector_dataset",
        geometry_type="Point",
        feature_count=1,
        column_info=COLUMNS,
    )
    await session.execute(
        text(
            f'CREATE TABLE "data"."{table}" (gid serial PRIMARY KEY, '
            "geom geometry(Point, 4326), geom_4326 geometry(Point, 4326), "
            "status text, note text, n integer, big bigint, amount numeric, "
            "flag boolean, day date)"
        )
    )
    gid = await session.scalar(
        text(
            f'INSERT INTO "data"."{table}" (geom, geom_4326, status, amount) '
            "VALUES (ST_SetSRID(ST_MakePoint(2.35, 48.85), 4326), "
            "ST_SetSRID(ST_MakePoint(2.35, 48.85), 4326), 'pending', "
            f"{EXACT_NUMERIC}) RETURNING gid"
        )
    )
    await session.commit()
    return dataset.id, table, gid


async def _drop(session, table: str) -> None:
    await session.execute(text(f'DROP TABLE IF EXISTS "data"."{table}"'))
    await session.commit()


async def _entries(session, dataset_id, action: str) -> list[AuditLog]:
    session.expire_all()
    rows = await session.scalars(
        select(AuditLog)
        .where(AuditLog.resource_id == dataset_id, AuditLog.action == action)
        .order_by(AuditLog.created_at)
    )
    return list(rows)


def _history_entry(resp, action: str = "feature.update") -> dict:
    assert resp.status_code == 200, resp.text
    return next(log for log in resp.json()["logs"] if log["action"] == action)


EDIT = {
    "status": "approved",
    "note": "",
    "n": 0,
    "flag": False,
    "big": 9007199254740993,
    "day": "2026-12-16",
    "amount": 1,
}
EXPECTED_CHANGES = [
    {"field": "amount", "old": EXACT_NUMERIC, "new": "1"},
    {"field": "big", "old": None, "new": "9007199254740993"},
    {"field": "day", "old": None, "new": "2026-12-16"},
    {"field": "flag", "old": None, "new": "false"},
    {"field": "n", "old": None, "new": "0"},
    {"field": "note", "old": None, "new": ""},
    {"field": "status", "old": "pending", "new": "approved"},
]


def _response_changes(property_values: dict) -> list[dict]:
    return [
        {key: change[key] for key in ("field", "old", "new")}
        for change in property_values["changes"]
    ]


@pytest.mark.anyio
async def test_values_reach_only_the_owner_and_admins(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    owner_headers, owner_id = await _create_test_user(
        client, admin_auth_header, "editor"
    )
    editor_headers, _ = await _create_test_user(client, admin_auth_header, "editor")
    viewer_headers, _ = await _create_test_user(client, admin_auth_header, "viewer")
    dataset_id, table, gid = await _seed(test_db_session, uuid.UUID(owner_id))
    try:
        resp = await client.patch(
            f"/datasets/{dataset_id}/features/{gid}",
            json={"properties": EDIT},
            headers=owner_headers,
        )
        assert resp.status_code == 200, resp.text

        history = f"/datasets/{dataset_id}/history"
        for headers in (owner_headers, admin_auth_header):
            entry = _history_entry(await client.get(history, headers=headers))
            assert _response_changes(entry["property_values"]) == EXPECTED_CHANGES
            assert entry["property_values"]["omitted"] == []
            assert "property_values" not in entry["details"]

        for headers in (editor_headers, viewer_headers, None):
            resp = await client.get(history, headers=headers)
            entry = _history_entry(resp)
            assert entry["property_values"] is None
            assert entry["details"] is None
            assert "approved" not in resp.text

        listed = await client.get(
            "/admin/audit-logs/",
            params={"resource_id": str(dataset_id), "action": "feature.update"},
            headers=admin_auth_header,
        )
        entry = _history_entry(listed)
        assert _response_changes(entry["property_values"]) == EXPECTED_CHANGES
        assert "property_values" not in entry["details"]
        refused = await client.get(
            "/admin/audit-logs/",
            params={"resource_id": str(dataset_id)},
            headers=owner_headers,
        )
        assert refused.status_code == 403

        params = {"resource_id": str(dataset_id), "action": "feature.update"}
        exported = await client.get(
            "/admin/audit-logs/export/json", params=params, headers=admin_auth_header
        )
        assert exported.status_code == 200, exported.text
        (row,) = json.loads(exported.text)
        assert row["details"]["property_values"]["changes"] == EXPECTED_CHANGES
        exported = await client.get(
            "/admin/audit-logs/export/csv", params=params, headers=admin_auth_header
        )
        assert exported.status_code == 200, exported.text
        (row,) = list(csv.DictReader(io.StringIO(exported.text)))
        details = json.loads(row["details"])
        assert details["property_values"]["changes"] == EXPECTED_CHANGES

        # Ownership is checked when the history is read, so a former owner
        # loses the values of edits they made themselves.
        admin_id = await get_user_id(test_db_session, "admin")
        await test_db_session.execute(
            text(
                "UPDATE catalog.records SET created_by = :admin WHERE id = "
                "(SELECT record_id FROM catalog.datasets WHERE id = :id)"
            ),
            {"admin": admin_id, "id": dataset_id},
        )
        await test_db_session.commit()
        resp = await client.get(history, headers=owner_headers)
        entry = _history_entry(resp)
        assert entry["property_values"] is None
        assert "approved" not in resp.text
    finally:
        await _drop(test_db_session, table)


@pytest.mark.anyio
async def test_unchanged_property_sent_again_is_not_recorded(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    admin_id = await get_user_id(test_db_session, "admin")
    dataset_id, table, gid = await _seed(test_db_session, admin_id)
    url = f"/datasets/{dataset_id}/features/{gid}"
    try:
        resp = await client.patch(
            url,
            json={"properties": {"status": "pending", "note": "checked"}},
            headers=admin_auth_header,
        )
        assert resp.status_code == 200, resp.text
        resp = await client.patch(
            url, json={"properties": {"status": "pending"}}, headers=admin_auth_header
        )
        assert resp.status_code == 200, resp.text

        first, second = await _entries(test_db_session, dataset_id, "feature.update")
        assert first.details["property_values"] == {
            "changes": [{"field": "note", "old": None, "new": "checked"}]
        }
        assert first.details["property_fields"] == ["note", "status"]
        assert "property_values" not in second.details
    finally:
        await _drop(test_db_session, table)


@pytest.mark.anyio
async def test_replace_records_values_and_geometry_stays_a_flag(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    admin_id = await get_user_id(test_db_session, "admin")
    dataset_id, table, gid = await _seed(test_db_session, admin_id)
    url = f"/datasets/{dataset_id}/features/{gid}"
    try:
        resp = await client.put(
            url,
            json={"geometry": POINT, "properties": {"status": "done"}},
            headers=admin_auth_header,
        )
        assert resp.status_code == 200, resp.text
        resp = await client.patch(
            url,
            json={"geometry": {"type": "Point", "coordinates": [0, 0]}},
            headers=admin_auth_header,
        )
        assert resp.status_code == 200, resp.text

        (replaced,) = await _entries(test_db_session, dataset_id, "feature.replace")
        assert replaced.details["property_values"] == {
            "changes": [
                {"field": "amount", "old": EXACT_NUMERIC, "new": None},
                {"field": "status", "old": "pending", "new": "done"},
            ]
        }
        (moved,) = await _entries(test_db_session, dataset_id, "feature.update")
        assert moved.details["geometry_updated"] is True
        assert "property_values" not in moved.details
    finally:
        await _drop(test_db_session, table)


@pytest.mark.anyio
async def test_retried_create_records_one_entry_per_attempt(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    admin_id = await get_user_id(test_db_session, "admin")
    dataset_id, table, _ = await _seed(test_db_session, admin_id)
    url = f"/datasets/{dataset_id}/features/"
    key = uuid.uuid4().hex

    async def send(attempt: int, status: str):
        resp = await client.post(
            url,
            json={"geometry": POINT, "properties": {"status": status}},
            headers={
                **admin_auth_header,
                "Idempotency-Key": key,
                "Idempotency-Attempt": str(attempt),
            },
        )
        assert resp.status_code in (200, 201), resp.text

    try:
        await send(1, "draft")
        await send(1, "draft")
        await send(2, "final")
        await send(2, "final")

        assert len(await _entries(test_db_session, dataset_id, "feature.insert")) == 1
        (updated,) = await _entries(test_db_session, dataset_id, "feature.update")
        assert updated.details["property_values"] == {
            "changes": [{"field": "status", "old": "draft", "new": "final"}]
        }
    finally:
        await test_db_session.execute(
            text("DELETE FROM catalog.feature_create_keys WHERE dataset_id = :id"),
            {"id": dataset_id},
        )
        await test_db_session.commit()
        await _drop(test_db_session, table)


@pytest.mark.anyio
async def test_concurrent_edits_record_a_chain(client: AsyncClient, test_db_session):
    admin_id = await get_user_id(test_db_session, "admin")
    _, table, gid = await _seed(test_db_session, admin_id)
    try:
        async with (
            db_module.async_session() as first,
            db_module.async_session() as second,
        ):
            written = await update_feature(
                first, table, gid, None, {"status": "b"}, COLUMNS, "Point"
            )
            first_pid = await first.scalar(text("SELECT pg_backend_pid()"))
            waiting = asyncio.create_task(
                update_feature(
                    second, table, gid, None, {"status": "c"}, COLUMNS, "Point"
                )
            )
            await await_lock_wait_query(blocked_by=first_pid)
            await first.commit()
            later = await waiting
            await second.commit()
        assert written.property_changes == (("status", "pending", "b"),)
        assert later.property_changes == (("status", "b", "c"),)
    finally:
        await _drop(test_db_session, table)


@pytest.mark.anyio
async def test_long_values_are_compared_and_cut_in_the_database(
    client: AsyncClient, test_db_session
):
    admin_id = await get_user_id(test_db_session, "admin")
    _, table, gid = await _seed(test_db_session, admin_id)
    long_note = "x" * 200_000
    accented = "a" + "é" * 1000
    try:
        await test_db_session.execute(
            text(f'UPDATE "data"."{table}" SET note = :note WHERE gid = :gid'),
            {"note": long_note, "gid": gid},
        )
        await test_db_session.commit()
        async with db_module.async_session() as session:
            first = await update_feature(
                session,
                table,
                gid,
                None,
                {"note": long_note + "y", "status": accented},
                COLUMNS,
                "Point",
            )
            second = await update_feature(
                session, table, gid, None, {"status": "é" * 512}, COLUMNS, "Point"
            )
            await session.commit()

        head = VALUE_CAP_BYTES + 1
        assert first.property_changes == (
            ("note", "x" * head, "x" * head),
            ("status", "pending", accented),
        )
        values = property_values_detail(first.property_changes)["property_values"]
        assert values["changes"] == [
            {
                "field": "note",
                "old": "x" * VALUE_CAP_BYTES,
                "new": "x" * VALUE_CAP_BYTES,
                "old_cut": True,
                "new_cut": True,
            },
            {
                "field": "status",
                "old": "pending",
                "new": "a" + "é" * 511,
                "new_cut": True,
            },
        ]
        values = property_values_detail(second.property_changes)["property_values"]
        assert values["changes"] == [
            {
                "field": "status",
                "old": "a" + "é" * 511,
                "new": "é" * 512,
                "old_cut": True,
            }
        ]
    finally:
        await _drop(test_db_session, table)


@pytest.mark.anyio
async def test_a_malformed_stored_entry_gives_no_values_for_that_row(
    client: AsyncClient, admin_auth_header: dict, test_db_session
):
    admin_id = await get_user_id(test_db_session, "admin")
    dataset = await create_dataset(test_db_session, created_by=admin_id)
    good = {"changes": [{"field": "status", "old": "a", "new": "b"}]}
    for stored in ("garbage", {"changes": [{"bad": 1}]}, good):
        test_db_session.add(
            AuditLog(
                user_id=admin_id,
                action="feature.update",
                resource_type="dataset",
                resource_id=dataset.id,
                details={"gid": 1, "property_values": stored},
            )
        )
    await test_db_session.commit()

    resp = await client.get(
        f"/datasets/{dataset.id}/history", headers=admin_auth_header
    )
    assert resp.status_code == 200, resp.text
    logs = resp.json()["logs"]
    assert sorted(
        (log["property_values"] or {}).get("changes", [{}])[0].get("new", "-")
        for log in logs
    ) == ["-", "-", "b"]
    assert all(log["details"] == {"gid": 1} for log in logs)


def test_value_cap_counts_bytes_and_never_splits_a_character():
    exact = "x" * VALUE_CAP_BYTES
    accented = "a" + "é" * 600
    emoji = "ab" + "\U0001f600" * 300
    detail = property_values_detail(
        [("exact", None, exact), ("accented", accented, "b"), ("emoji", "c", emoji)]
    )
    by_field = {c["field"]: c for c in detail["property_values"]["changes"]}

    assert by_field["exact"] == {"field": "exact", "old": None, "new": exact}
    assert by_field["accented"]["old"] == "a" + "é" * 511
    assert by_field["accented"]["old_cut"] is True
    assert "new_cut" not in by_field["accented"]
    assert by_field["emoji"]["new"] == "ab" + "\U0001f600" * 255
    assert by_field["emoji"]["new_cut"] is True
    for change in by_field.values():
        for side in ("old", "new"):
            if change[side] is not None:
                assert len(change[side].encode()) <= VALUE_CAP_BYTES


def test_entry_over_the_total_bound_names_what_was_left_out():
    big = "v" * VALUE_CAP_BYTES
    changes = [(f"col_{i:03d}", big, big + "!") for i in range(40)]
    values = property_values_detail(changes)["property_values"]

    kept = [c["field"] for c in values["changes"]]
    assert kept and values["omitted"]
    assert sorted(kept + values["omitted"]) == [name for name, _, _ in changes]
    used = sum(
        len(c["field"]) + len(c["old"].encode()) + len(c["new"].encode())
        for c in values["changes"]
    )
    assert used <= ENTRY_CAP_BYTES
    assert all(c["new_cut"] for c in values["changes"])


def test_no_change_adds_nothing():
    assert property_values_detail([]) == {}


def test_a_new_reader_of_details_never_sees_values():
    response = AuditLogResponse(
        id=uuid.uuid4(),
        user_id=None,
        action="feature.update",
        resource_type="dataset",
        resource_id=uuid.uuid4(),
        details={"gid": 1, "property_values": {"changes": []}},
        ip_address=None,
        created_at=datetime.now(timezone.utc),
    )
    dumped = response.model_dump()
    assert dumped["details"] == {"gid": 1}
    assert dumped["property_values"] is None


def test_logs_never_carry_values():
    event = AuditEvent(
        user_id=None,
        action="feature.update",
        resource_type="dataset",
        details={
            "gid": 1,
            "property_values": {
                "changes": [{"field": "status", "old": "secret", "new": "x"}]
            },
        },
    )
    with capture_logs() as logs:
        report_audit_failure(event, RuntimeError("boom"))
    (logged,) = logs
    assert logged["details"] == {"gid": 1}
    assert "secret" not in repr(logged)
