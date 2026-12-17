"""The one-off sweep clears map images stored before stamping and keeps stamped ones."""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from sqlalchemy import select, update

import app.core.db as db_module
from app.core.config import settings
from app.modules.catalog.maps import clear_unstamped_images as sweep
from app.modules.catalog.maps.clear_unstamped_images import clear_unstamped_images
from app.modules.catalog.maps.models import Map
from app.modules.catalog.maps.service_crud import new_map_asset_key
from app.modules.catalog.maps.sharing import image_fingerprint
from app.platform.storage.provider import get_storage
from app.platform.write_fence import write_scope
from app.platform.storage.titiler_url import resolve_current_storage_key
from tests.factories import get_user_id

pytestmark = [
    pytest.mark.anyio,
    # The sweep clears every unstamped map image in the database.
    pytest.mark.xdist_group("map_image_sweep"),
]


def _key(prefix: str, map_id: uuid.UUID, *, stamped: bool) -> str:
    fingerprint = image_fingerprint([uuid.uuid4()]) if stamped else None
    return new_map_asset_key(prefix, map_id, "png", fingerprint=fingerprint)


async def _stored(key: str) -> bool:
    return await get_storage().exists(resolve_current_storage_key(key))


async def _map_with_images(session, *, thumbnail: bool | None, og_image: bool | None):
    """A map whose images are stamped (True), unstamped (False) or absent (None),
    with an object stored for each."""
    map_obj = Map(
        name=f"Sweep {uuid.uuid4().hex[:6]}",
        created_by=await get_user_id(session, "admin"),
    )
    session.add(map_obj)
    await session.flush()
    if thumbnail is not None:
        map_obj.thumbnail_uri = _key("maps/thumbnails", map_obj.id, stamped=thumbnail)
    if og_image is not None:
        map_obj.og_image_uri = _key("maps/og-images", map_obj.id, stamped=og_image)
    keys = (map_obj.thumbnail_uri, map_obj.og_image_uri)
    await session.commit()
    for key in keys:
        if key:
            await get_storage().put(resolve_current_storage_key(key), b"\x89PNG")
    return map_obj.id, keys


async def _images(map_id: uuid.UUID) -> tuple:
    async with db_module.async_session() as session:
        row = (
            await session.execute(
                select(Map.thumbnail_uri, Map.og_image_uri).where(Map.id == map_id)
            )
        ).one()
    return tuple(row)


async def test_unstamped_images_are_cleared_and_stamped_ones_kept(test_db_session):
    legacy, legacy_keys = await _map_with_images(
        test_db_session, thumbnail=False, og_image=False
    )
    mixed, (mixed_thumbnail, mixed_og) = await _map_with_images(
        test_db_session, thumbnail=True, og_image=False
    )
    stamped, stamped_keys = await _map_with_images(
        test_db_session, thumbnail=True, og_image=True
    )
    # The command opens its own session, which the app fences.
    write_scope(test_db_session).fenced = True

    report = await clear_unstamped_images(test_db_session, batch_size=1)

    assert await _images(legacy) == (None, None)
    for key in legacy_keys:
        assert not await _stored(key)
    assert await _images(mixed) == (mixed_thumbnail, None)
    assert await _stored(mixed_thumbnail)
    assert not await _stored(mixed_og)
    assert await _images(stamped) == stamped_keys
    for key in stamped_keys:
        assert await _stored(key)
    assert report.maps_checked >= 3
    assert report.images_cleared >= 3
    assert "maps checked" in report.format()


async def test_a_second_run_changes_nothing(test_db_session):
    map_id, _ = await _map_with_images(test_db_session, thumbnail=False, og_image=True)
    await clear_unstamped_images(test_db_session)
    after_first = await _images(map_id)

    again = await clear_unstamped_images(test_db_session)

    assert again.images_cleared == 0
    assert await _images(map_id) == after_first
    assert after_first[0] is None and after_first[1] is not None


async def test_dry_run_writes_nothing(test_db_session):
    map_id, keys = await _map_with_images(
        test_db_session, thumbnail=False, og_image=None
    )

    report = await clear_unstamped_images(test_db_session, dry_run=True)

    assert report.images_cleared >= 1
    assert await _images(map_id) == keys
    assert await _stored(keys[0])
    assert report.format().startswith("Dry run")


async def test_an_image_replaced_by_a_stamped_one_before_the_lock_is_kept(
    test_db_session, monkeypatch
):
    """The keys are read again under the lock, so a stamped upload that lands
    between the batch read and the lock is not cleared."""
    map_id, _ = await _map_with_images(test_db_session, thumbnail=False, og_image=None)
    replacement = _key("maps/thumbnails", map_id, stamped=True)
    await get_storage().put(resolve_current_storage_key(replacement), b"\x89PNG")
    real_lock = sweep.lock_map_for_asset_write

    async def _upload_then_lock(session, locked_id, **kwargs):
        if locked_id == map_id:
            async with db_module.async_session() as uploader:
                await uploader.execute(
                    update(Map)
                    .where(Map.id == map_id)
                    .values(thumbnail_uri=replacement)
                )
                await uploader.commit()
        return await real_lock(session, locked_id, **kwargs)

    monkeypatch.setattr(sweep, "lock_map_for_asset_write", _upload_then_lock)

    await clear_unstamped_images(test_db_session)

    assert await _images(map_id) == (replacement, None)
    assert await _stored(replacement)


def test_command_refuses_multi_tenant_mode_before_touching_anything(
    monkeypatch, capsys
):
    import app.core.tenancy as tenancy

    def _must_not_run(*args, **kwargs):
        raise AssertionError("the sweep ran in multi-tenant mode")

    monkeypatch.setattr(tenancy, "is_multi_tenant", lambda: True)
    monkeypatch.setattr(sweep, "clear_unstamped_images", _must_not_run)

    assert sweep.main([]) == 2
    assert "single-organization installs only" in capsys.readouterr().err


async def test_a_map_another_change_holds_is_skipped_and_named(test_db_session):
    map_id, keys = await _map_with_images(
        test_db_session, thumbnail=False, og_image=False
    )
    async with db_module.async_session() as holder:
        await holder.execute(select(Map.id).where(Map.id == map_id).with_for_update())
        report = await clear_unstamped_images(test_db_session)
        await holder.rollback()

    assert map_id in report.skipped
    assert f"map {map_id}: skipped" in report.format()
    assert await _images(map_id) == keys
    for key in keys:
        assert await _stored(key)


def test_command_exits_1_when_a_map_was_skipped(monkeypatch, capsys):
    """A skipped map leaves work for a rerun, so the exit status says so."""
    held = uuid.uuid4()

    async def _skipping(session, *, dry_run=False):
        return sweep.SweepReport(maps_checked=1, skipped=[held])

    monkeypatch.setattr(sweep, "load_extensions", lambda: None)
    monkeypatch.setattr(sweep, "init_storage", lambda: None)
    monkeypatch.setattr(sweep, "clear_unstamped_images", _skipping)

    assert sweep.main([]) == 1
    assert f"map {held}: skipped" in capsys.readouterr().out


async def test_command_clears_an_image_in_a_fresh_process(test_db_session):
    """The documented command, run as its own process, clears the row and
    deletes the stored object."""
    from tests.conftest import _db_unavailable_reason

    if _db_unavailable_reason is not None:
        pytest.skip(f"Postgres unreachable: {_db_unavailable_reason}")
    map_id, (thumbnail, _) = await _map_with_images(
        test_db_session, thumbnail=False, og_image=None
    )
    backend_dir = Path(__file__).resolve().parents[1]
    # A URL override, from a value in the environment or the root .env, would
    # take precedence over the test database and point the run at another
    # database, such as the dev one inside the container. An empty value
    # beats the .env file and reads as unset.
    env = dict(os.environ)
    env["DATABASE_URL_OVERRIDE"] = ""
    env["TILE_DATABASE_URL_OVERRIDE"] = ""
    env["PYTHONPATH"] = str(backend_dir)
    # The command reads settings.database_url, not the test URL, and its
    # own storage settings, so point both at this test's.
    env["POSTGRES_DB"] = os.environ["POSTGRES_DB_TEST"]
    env["STORAGE_PROVIDER"] = "local"
    env["UPLOAD_STAGING_DIR"] = settings.upload_staging_dir
    result = subprocess.run(
        [sys.executable, "-m", "app.modules.catalog.maps.clear_unstamped_images"],
        cwd=backend_dir,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert "maps checked" in result.stdout
    assert await _images(map_id) == (None, None)
    assert not await _stored(thumbnail)
