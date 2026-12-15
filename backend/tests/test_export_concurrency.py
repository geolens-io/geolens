"""Cold export conversions are capped per process and shed with a retry."""

import asyncio
import uuid

import pytest
from httpx import AsyncClient

from app.processing.export.ogr import FORMAT_MAP, ExportError

from tests.factories import create_dataset, get_user_id


async def _dataset(session, name: str):
    admin_id = await get_user_id(session, "admin")
    return await create_dataset(
        session, created_by=admin_id, name=name, visibility="public"
    )


def _fake_export(tmp_path, gate: asyncio.Event | None = None, fail: bool = False):
    async def _export(table_name, dataset_name, format_key, *, schema, **kwargs):
        if gate is not None:
            await gate.wait()
        if fail:
            raise ExportError("boom")
        out_dir = tmp_path / uuid.uuid4().hex
        out_dir.mkdir()
        path = out_dir / f"{dataset_name}.gpkg"
        path.write_bytes(b"mock export data")
        return str(path), path.name, FORMAT_MAP["gpkg"]["media"]

    return _export


@pytest.mark.anyio
async def test_conversion_overflow_gets_429_with_retry_after(
    client: AsyncClient, test_db_session, monkeypatch, tmp_path
):
    first = await _dataset(test_db_session, "ExportCapOne")
    second = await _dataset(test_db_session, "ExportCapTwo")
    gate = asyncio.Event()
    monkeypatch.setattr(
        "app.processing.export.router._conversion_slots", asyncio.Semaphore(1)
    )
    monkeypatch.setattr(
        "app.processing.export.selection.export_dataset", _fake_export(tmp_path, gate)
    )

    running = asyncio.create_task(
        client.get(f"/datasets/{first.id}/export", params={"format": "gpkg"})
    )
    # test-wait: lets the first export take the slot before the second is shed
    await asyncio.sleep(0.5)
    shed = await client.get(f"/datasets/{second.id}/export", params={"format": "gpkg"})
    assert shed.status_code == 429
    assert int(shed.headers["retry-after"]) > 0

    gate.set()
    assert (await running).status_code == 200
    retry = await client.get(f"/datasets/{second.id}/export", params={"format": "gpkg"})
    assert retry.status_code == 200


@pytest.mark.anyio
async def test_failed_conversion_releases_its_slot(
    client: AsyncClient, test_db_session, monkeypatch, tmp_path
):
    ds = await _dataset(test_db_session, "ExportCapFail")
    slots = asyncio.Semaphore(1)
    monkeypatch.setattr("app.processing.export.router._conversion_slots", slots)
    monkeypatch.setattr(
        "app.processing.export.selection.export_dataset",
        _fake_export(tmp_path, fail=True),
    )

    resp = await client.get(f"/datasets/{ds.id}/export", params={"format": "gpkg"})
    assert resp.status_code == 500
    assert not slots.locked()


@pytest.mark.anyio
async def test_overload_skips_planning_for_both_verbs_but_serves_hits(
    client, test_db_session, monkeypatch, tmp_path
):
    from unittest.mock import AsyncMock

    from app.processing.export import selection

    ds = await _dataset(test_db_session, "ExportAdmission")
    url = f"/datasets/{ds.id}/export"
    monkeypatch.setattr(selection, "export_dataset", _fake_export(tmp_path))
    warm = await client.get(url, params={"format": "gpkg"})
    assert warm.status_code == 200

    check = AsyncMock(wraps=selection.check_selection)
    monkeypatch.setattr(selection, "check_selection", check)
    monkeypatch.setattr(
        "app.processing.export.router._conversion_slots", asyncio.Semaphore(0)
    )

    for method in ("GET", "HEAD"):
        hit = await client.request(
            method, url, params={"format": "gpkg"}, headers={"Range": "bytes=0-3"}
        )
        assert hit.status_code == (206 if method == "GET" else 200)
        assert hit.headers["etag"] == warm.headers["etag"]
        for params in ({"format": "gpkg", "where": "1=1"}, {"format": "parquet"}):
            busy = await client.request(method, url, params=params)
            check.assert_not_awaited()
            assert busy.status_code == 429
            assert int(busy.headers["retry-after"]) > 0
    assert (await client.get(f"/collections/datasets/items/{ds.id}")).status_code == 200
