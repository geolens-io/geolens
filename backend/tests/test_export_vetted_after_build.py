"""An export whose dataset was hidden while it was built is refused, and one
whose dataset was edited while it was built is discarded; neither is stored."""

from __future__ import annotations

import os
import uuid
from datetime import timedelta
from pathlib import Path

import pytest
import sqlalchemy
from sqlalchemy import text
from sqlalchemy.pool import NullPool

from app.core.config import settings
from app.platform.storage import get_storage
from tests import test_export_artifact_cache_1532 as artifact_tests
from tests import test_export_parquet as parquet_tests

_dataset = artifact_tests._dataset
_url = artifact_tests._url
conversions = artifact_tests.conversions
_long_ttl = artifact_tests._long_ttl
parquet_dataset = parquet_tests.parquet_dataset

pytestmark = pytest.mark.anyio


@pytest.fixture
def writer():
    engine = sqlalchemy.create_engine(
        settings.test_database_url_sync, poolclass=NullPool
    )
    yield engine
    engine.dispose()


def _while_converting(conversions, monkeypatch, write) -> list[str]:
    """Run ``write`` during the conversion; returns the conversions' paths."""
    convert = conversions.__call__
    paths: list[str] = []

    async def converting(*args, **kwargs):
        path, filename, media = await convert(*args, **kwargs)
        write()
        paths.append(path)
        return path, filename, media

    monkeypatch.setattr("app.processing.export.selection.export_dataset", converting)
    return paths


def _stored(dataset_id) -> list[Path]:
    return [
        path
        for path in Path(get_storage().base_dir).rglob("*")
        if str(dataset_id) in str(path) and path.is_file()
    ]


async def test_an_export_hidden_while_it_was_built_is_refused(
    client, test_db_session, writer, conversions, monkeypatch
):
    dataset = await _dataset(test_db_session, "Hidden While Built")
    record_id = dataset.record_id

    def hide() -> None:
        with writer.begin() as conn:
            conn.execute(
                text(
                    "UPDATE catalog.records SET visibility = 'private' WHERE id = :id"
                ),
                {"id": record_id},
            )

    paths = _while_converting(conversions, monkeypatch, hide)
    response = await client.get(
        _url(dataset.id), headers={"Accept-Encoding": "identity"}
    )

    assert response.status_code == 404, response.text
    assert paths and not os.path.exists(paths[0])
    assert _stored(dataset.id) == []


async def test_an_export_edited_while_it_was_built_is_not_stored(
    client, test_db_session, writer, conversions, monkeypatch, admin_auth_header
):
    dataset = await _dataset(test_db_session, "Edited While Built")

    def edit() -> None:
        with writer.begin() as conn:
            conn.execute(
                text(
                    "UPDATE catalog.datasets SET tile_cache_version = "
                    "tile_cache_version + 1 WHERE id = :id"
                ),
                {"id": dataset.id},
            )

    paths = _while_converting(conversions, monkeypatch, edit)
    response = await client.get(
        _url(dataset.id),
        headers={**admin_auth_header, "Accept-Encoding": "identity"},
    )

    assert response.status_code == 503, response.text
    assert paths and not os.path.exists(paths[0])
    assert _stored(dataset.id) == []


async def test_an_export_whose_caller_signed_out_while_it_was_built_gets_401(
    client, test_db_session, writer, conversions, monkeypatch, admin_auth_header
):
    from tests.factories import create_user

    headers, user_id = await create_user(client, admin_auth_header, "admin")
    dataset = await _dataset(test_db_session, "Signed Out While Built")

    def sign_out() -> None:
        with writer.begin() as conn:
            conn.execute(
                text(
                    "UPDATE catalog.users SET token_version = token_version + 1 "
                    "WHERE id = :id"
                ),
                {"id": user_id},
            )

    paths = _while_converting(conversions, monkeypatch, sign_out)
    response = await client.get(
        _url(dataset.id), headers={**headers, "Accept-Encoding": "identity"}
    )

    assert response.status_code == 401, response.text
    assert paths and not os.path.exists(paths[0])
    assert _stored(dataset.id) == []


async def test_an_export_whose_api_key_expired_while_it_was_built_gets_401(
    client, writer, parquet_dataset, monkeypatch, admin_auth_header
):
    from app.processing.export import parquet

    minted = await client.post(
        "/auth/api-keys/", json={"name": "expiring"}, headers=admin_auth_header
    )
    assert minted.status_code == 201, minted.text
    key_id = uuid.UUID(minted.json()["id"])
    write = parquet.export_parquet

    async def write_then_expire(db, *args, **kwargs):
        built = await write(db, *args, **kwargs)
        # The key ends after the transaction that read the rows began and
        # before the build is checked, as it can during a long build.
        began = await db.scalar(text("SELECT now()"))
        with writer.begin() as conn:
            conn.execute(
                text("UPDATE catalog.api_keys SET expires_at = :at WHERE id = :id"),
                {"at": began + timedelta(microseconds=1), "id": key_id},
            )
        return built

    monkeypatch.setattr(parquet, "export_parquet", write_then_expire)
    try:
        response = await client.get(
            f"/datasets/{parquet_dataset.id}/export?format=parquet",
            headers={"X-Api-Key": minted.json()["key"], "Accept-Encoding": "identity"},
        )
    finally:
        with writer.begin() as conn:
            # A leftover expiring key would block a schema downgrade later in
            # the run.
            conn.execute(
                text("DELETE FROM catalog.api_keys WHERE id = :id"), {"id": key_id}
            )

    assert response.status_code == 401, response.text
    assert _stored(parquet_dataset.id) == []
