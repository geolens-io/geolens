"""Reads that need a write or a newer snapshot get them without leaving the
request's read snapshot behind: a VRT share probe on its own session, and an
inline rehydrate that moves the request to a snapshot that sees the table and
vets the dataset again."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
import sqlalchemy
from sqlalchemy import select, text, update
from sqlalchemy.pool import NullPool

from app.core.config import settings
from app.modules.auth.models import ApiKey
from app.modules.catalog.datasets.domain.models import Record
from tests.factories import create_dataset, create_user, get_user_id
from tests.test_dataset_group_grants import _new_group
from tests.test_map_share_confirmation import _add_layer, _share_dataset, _share_map
from tests.test_vrt_source_authz_1172 import (
    _create_raster_dataset,
    _create_vrt_dataset,
    _link_source,
)

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.usefixtures("_init_tile_pool_for_tests"),
]

_ROUTES = {
    "items": ("/collections/{id}/items", "rehydrated"),
    "queryables": ("/collections/{id}/queryables", '"label"'),
    "feature": ("/collections/{id}/items/1", "rehydrated"),
}


@pytest.fixture
def writer():
    engine = sqlalchemy.create_engine(
        settings.test_database_url_sync, poolclass=NullPool
    )
    yield engine
    engine.dispose()


async def test_get_visibility_check_probes_a_vrt_on_its_own_session(
    client, admin_auth_header, test_db_session
):
    owner, owner_id = await create_user(client, admin_auth_header, "editor")
    _, outsider_id = await create_user(client, admin_auth_header, "viewer")
    source = await _create_raster_dataset(
        test_db_session,
        created_by=await get_user_id(test_db_session, "admin"),
        visibility="restricted",
    )
    readers = await _new_group(client, admin_auth_header, [owner_id])
    await _share_dataset(client, source, [readers], admin_auth_header)
    vrt = await _create_vrt_dataset(
        test_db_session, created_by=uuid.UUID(owner_id), visibility="private"
    )
    await _link_source(test_db_session, vrt, source, 0)
    await test_db_session.commit()
    wider = await _new_group(client, admin_auth_header, [owner_id, outsider_id])
    created = await client.post("/maps/", json={"name": "vrt map"}, headers=owner)
    map_id = created.json()["id"]
    await _add_layer(client, map_id, vrt, owner)
    shared = await _share_map(client, map_id, [wider], owner, "map_only")
    assert shared.status_code == 200, shared.text

    resp = await client.get(f"/maps/{map_id}/visibility-check/", headers=owner)
    assert resp.status_code == 200, resp.text
    gaps = resp.json()["hidden_from_groups"]
    assert [g["can_share"] for g in gaps] == [False], resp.text


def _inline_rehydrate(writer, *, then=None):
    from app.platform.extensions.protocols import TableReadinessResult

    class InlineRehydrate:
        async def prepare_table_for_read(self, *, table_name: str, tenant_id: str):
            with writer.begin() as conn:
                conn.execute(
                    text(
                        f"CREATE TABLE data.{table_name} (gid SERIAL PRIMARY KEY, "
                        "label text, geom geometry(Point, 4326), "
                        "geom_4326 geometry(Point, 4326))"
                    )
                )
                conn.execute(
                    text(
                        f"INSERT INTO data.{table_name} (label, geom, geom_4326) "
                        "VALUES ('rehydrated', ST_SetSRID(ST_MakePoint(1, 2), 4326), "
                        "ST_SetSRID(ST_MakePoint(1, 2), 4326))"
                    )
                )
                if then is not None:
                    then(conn)
            return TableReadinessResult(status="hydrated", job_id=None)

    return InlineRehydrate()


def _quality(overall: float) -> dict:
    # The row stays in the session's database, where later tests list it
    # through DatasetResponse, so it must hold a valid quality detail.
    return {
        "overall": overall,
        "metadata_completeness": overall,
        "attribute_completeness": overall,
    }


async def _cold_dataset(session, created_by, **kwargs):
    return await create_dataset(
        session,
        created_by=created_by,
        table_name=f"cold_{uuid.uuid4().hex[:12]}",
        geometry_type="POINT",
        feature_count=1,
        record_status="cold",
        column_info=[{"name": "label", "type": "text"}],
        **kwargs,
    )


async def _read_while_rehydrating(
    client, monkeypatch, writer, dataset, path, extension, headers
):
    import app.platform.extensions as ext_mod
    from app.standards.ogc import router as ogc_router

    monkeypatch.setitem(ext_mod._extensions, "data_serving", extension)
    monkeypatch.setattr(ogc_router, "is_multi_tenant", lambda: True)
    try:
        return await client.get(path.format(id=dataset.id), headers=headers)
    finally:
        with writer.begin() as conn:
            conn.execute(text(f"DROP TABLE IF EXISTS data.{dataset.table_name}"))


@pytest.mark.parametrize("route", sorted(_ROUTES))
async def test_a_read_sees_a_table_rehydrated_inline_during_the_request(
    client, test_db_session, writer, monkeypatch, admin_auth_header, route
):
    dataset = await _cold_dataset(
        test_db_session, await get_user_id(test_db_session, "admin")
    )
    path, expected = _ROUTES[route]
    response = await _read_while_rehydrating(
        client,
        monkeypatch,
        writer,
        dataset,
        path,
        _inline_rehydrate(writer),
        admin_auth_header,
    )
    assert response.status_code == 200, response.text
    assert expected in response.text, response.text


@pytest.mark.parametrize("route", sorted(_ROUTES))
async def test_a_dataset_transferred_during_an_inline_rehydrate_is_vetted_again(
    client, test_db_session, writer, monkeypatch, admin_auth_header, route
):
    owner, owner_id = await create_user(client, admin_auth_header, "editor")
    admin_id = await get_user_id(test_db_session, "admin")
    dataset = await _cold_dataset(
        test_db_session, uuid.UUID(owner_id), visibility="private"
    )
    record_id = dataset.record_id

    def transfer(conn) -> None:
        conn.execute(
            update(Record).where(Record.id == record_id).values(created_by=admin_id)
        )

    path, _expected = _ROUTES[route]
    response = await _read_while_rehydrating(
        client,
        monkeypatch,
        writer,
        dataset,
        path,
        _inline_rehydrate(writer, then=transfer),
        owner,
    )
    assert response.status_code == 404, response.text
    assert "rehydrated" not in response.text


async def test_a_join_column_repair_refuses_a_caller_signed_out_meanwhile(
    client, test_db_session, writer, admin_auth_header, monkeypatch
):
    from app.modules.catalog.datasets.domain import relationship_columns
    from app.modules.catalog.datasets.domain.models import Dataset

    headers, user_id = await create_user(client, admin_auth_header, "admin")
    source = await create_dataset(
        test_db_session,
        created_by=uuid.UUID(user_id),
        name="Repair Source",
        column_info=[{"name": "target_id", "type": "integer"}],
    )
    target = await create_dataset(
        test_db_session,
        created_by=uuid.UUID(user_id),
        name="Repair Target",
        column_info=[{"name": "target_id", "type": "integer"}],
    )
    for ds in (source, target):
        await test_db_session.execute(
            text(
                f"CREATE TABLE data.{ds.table_name} "
                "(gid integer PRIMARY KEY, target_id integer)"
            )
        )
    await test_db_session.execute(
        text(f"INSERT INTO data.{source.table_name} (gid, target_id) VALUES (1, 42)")
    )
    await test_db_session.commit()
    created = await client.post(
        f"/datasets/{source.id}/relationships/",
        json={
            "target_dataset_id": str(target.record_id),
            "source_column": "target_id",
            "target_column": "target_id",
        },
        headers=headers,
    )
    assert created.status_code == 201, created.text
    await test_db_session.execute(
        text(f"ALTER TABLE data.{target.table_name} DROP COLUMN target_id")
    )
    await test_db_session.commit()

    release = relationship_columns.release_for_wait

    async def release_then_sign_out(session) -> None:
        await release(session)
        with writer.begin() as conn:
            conn.execute(
                text(
                    "UPDATE catalog.users SET token_version = token_version + 1 "
                    "WHERE id = :id"
                ),
                {"id": uuid.UUID(user_id)},
            )

    monkeypatch.setattr(relationship_columns, "release_for_wait", release_then_sign_out)
    response = await client.get(
        f"/datasets/{source.id}/features/1/related/{created.json()['id']}/",
        headers=headers,
    )
    assert response.status_code == 401, response.text
    stored = await test_db_session.scalar(
        sqlalchemy.select(Dataset.column_info).where(Dataset.id == target.id)
    )
    assert [c["name"] for c in stored] == ["target_id"]


async def test_a_first_read_score_never_replaces_a_score_stored_meanwhile(
    client, test_db_session, writer, admin_auth_header, monkeypatch
):
    from app.modules.catalog.datasets.domain.models import Dataset
    from app.platform.extensions import get_catalog_port

    dataset = await create_dataset(
        test_db_session, created_by=await get_user_id(test_db_session, "admin")
    )
    port_cls = type(get_catalog_port())

    async def score_while_an_owner_refreshes(self, *args, **kwargs) -> dict:
        with writer.begin() as conn:
            conn.execute(
                update(Dataset)
                .where(Dataset.id == dataset.id)
                .values(quality_detail=_quality(99))
            )
        return _quality(1)

    monkeypatch.setattr(
        port_cls, "compute_quality_score", score_while_an_owner_refreshes
    )
    response = await client.get(
        f"/datasets/{dataset.id}/validate/", headers=admin_auth_header
    )
    assert response.status_code == 200, response.text
    stored = await test_db_session.scalar(
        sqlalchemy.select(Dataset.quality_detail).where(Dataset.id == dataset.id)
    )
    assert stored == _quality(99)


async def test_a_refreshed_score_never_replaces_the_score_of_a_table_replaced_meanwhile(
    client, test_db_session, writer, admin_auth_header, monkeypatch
):
    from app.modules.catalog.datasets.domain.models import Dataset
    from app.platform.extensions import get_catalog_port

    dataset = await create_dataset(
        test_db_session, created_by=await get_user_id(test_db_session, "admin")
    )

    async def score_while_a_replacement_commits(self, *args, **kwargs) -> dict:
        with writer.begin() as conn:
            conn.execute(
                update(Dataset)
                .where(Dataset.id == dataset.id)
                .values(
                    quality_detail=_quality(99),
                    tile_cache_version=sqlalchemy.func.coalesce(
                        Dataset.tile_cache_version, 1
                    )
                    + 1,
                )
            )
        return _quality(1)

    monkeypatch.setattr(
        type(get_catalog_port()),
        "compute_quality_score",
        score_while_a_replacement_commits,
    )
    response = await client.get(
        f"/datasets/{dataset.id}/validate/?refresh=true", headers=admin_auth_header
    )
    assert response.status_code == 200, response.text
    stored = await test_db_session.scalar(
        sqlalchemy.select(Dataset.quality_detail).where(Dataset.id == dataset.id)
    )
    assert stored == _quality(99)


async def test_a_refreshed_score_is_stored_after_a_feature_edit_meanwhile(
    client, test_db_session, writer, admin_auth_header, monkeypatch
):
    from app.modules.catalog.datasets.domain.models import Dataset
    from app.platform.extensions import get_catalog_port

    dataset = await create_dataset(
        test_db_session, created_by=await get_user_id(test_db_session, "admin")
    )

    async def score_while_a_feature_edit_commits(self, *args, **kwargs) -> dict:
        # A feature edit rolls the version and stores no score.
        with writer.begin() as conn:
            conn.execute(
                update(Dataset)
                .where(Dataset.id == dataset.id)
                .values(
                    tile_cache_version=sqlalchemy.func.coalesce(
                        Dataset.tile_cache_version, 1
                    )
                    + 1
                )
            )
        return _quality(7)

    monkeypatch.setattr(
        type(get_catalog_port()),
        "compute_quality_score",
        score_while_a_feature_edit_commits,
    )
    response = await client.get(
        f"/datasets/{dataset.id}/validate/?refresh=true", headers=admin_auth_header
    )
    assert response.status_code == 200, response.text
    stored = await test_db_session.scalar(
        sqlalchemy.select(Dataset.quality_detail).where(Dataset.id == dataset.id)
    )
    assert stored == _quality(7)


async def test_an_api_key_refresh_survives_its_owner_signing_out_meanwhile(
    client, test_db_session, writer, admin_auth_header, monkeypatch
):
    from app.modules.catalog.datasets.domain.models import Dataset
    from app.platform.extensions import get_catalog_port

    headers, user_id = await create_user(client, admin_auth_header, "admin")
    created = await client.post(
        "/auth/api-keys/", json={"name": "refresh"}, headers=headers
    )
    assert created.status_code == 201, created.text
    key_headers = {"X-Api-Key": created.json()["key"]}
    dataset = await create_dataset(test_db_session, created_by=uuid.UUID(user_id))
    port_cls = type(get_catalog_port())

    async def score_while_the_owner_signs_out(self, *args, **kwargs) -> dict:
        with writer.begin() as conn:
            conn.execute(
                text(
                    "UPDATE catalog.users SET token_version = token_version + 1 "
                    "WHERE id = :id"
                ),
                {"id": uuid.UUID(user_id)},
            )
        return _quality(42)

    monkeypatch.setattr(
        port_cls, "compute_quality_score", score_while_the_owner_signs_out
    )
    response = await client.get(
        f"/datasets/{dataset.id}/validate/?refresh=true", headers=key_headers
    )
    with writer.begin() as conn:
        # A leftover key would block a schema downgrade later in the run.
        conn.execute(
            text("DELETE FROM catalog.api_keys WHERE id = :id"),
            {"id": uuid.UUID(created.json()["id"])},
        )
    assert response.status_code == 200, response.text
    stored = await test_db_session.scalar(
        sqlalchemy.select(Dataset.quality_detail).where(Dataset.id == dataset.id)
    )
    assert stored == _quality(42)


async def test_a_refresh_by_a_caller_signed_out_meanwhile_gets_401_for_a_deleted_dataset(
    client, test_db_session, writer, admin_auth_header, monkeypatch
):
    from app.platform.extensions import get_catalog_port

    headers, user_id = await create_user(client, admin_auth_header, "admin")
    dataset = await create_dataset(test_db_session, created_by=uuid.UUID(user_id))
    dataset_id, record_id = dataset.id, dataset.record_id

    async def score_while_both_go(self, *args, **kwargs) -> dict:
        with writer.begin() as conn:
            conn.execute(
                text(
                    "UPDATE catalog.users SET token_version = token_version + 1 "
                    "WHERE id = :id"
                ),
                {"id": uuid.UUID(user_id)},
            )
            conn.execute(
                text("DELETE FROM catalog.datasets WHERE id = :id"), {"id": dataset_id}
            )
            conn.execute(
                text("DELETE FROM catalog.records WHERE id = :id"), {"id": record_id}
            )
        return _quality(3)

    monkeypatch.setattr(
        type(get_catalog_port()), "compute_quality_score", score_while_both_go
    )
    response = await client.get(
        f"/datasets/{dataset_id}/validate/?refresh=true", headers=headers
    )
    assert response.status_code == 401, response.text


async def test_a_get_with_an_api_key_records_its_use(
    client, admin_auth_header, test_db_session
):
    minted = await client.post(
        "/auth/api-keys/", json={"name": "read use"}, headers=admin_auth_header
    )
    assert minted.status_code == 201, minted.text

    resp = await client.get("/auth/me/", headers={"X-Api-Key": minted.json()["key"]})

    assert resp.status_code == 200, resp.text
    await test_db_session.commit()
    last_used = await test_db_session.scalar(
        select(ApiKey.last_used_at).where(ApiKey.id == minted.json()["id"])
    )
    assert last_used is not None


async def test_a_key_use_recorded_after_the_request_keeps_a_newer_one(
    client, test_db_session, writer, admin_auth_header, monkeypatch
):
    from app.platform.extensions import get_catalog_port

    minted = await client.post(
        "/auth/api-keys/", json={"name": "slow read"}, headers=admin_auth_header
    )
    assert minted.status_code == 201, minted.text
    key_id = uuid.UUID(minted.json()["id"])
    dataset = await create_dataset(
        test_db_session, created_by=await get_user_id(test_db_session, "admin")
    )
    newer = datetime.now(timezone.utc) + timedelta(minutes=5)

    async def score_while_a_later_request_records_its_use(self, *args, **kwargs):
        with writer.begin() as conn:
            conn.execute(
                update(ApiKey).where(ApiKey.id == key_id).values(last_used_at=newer)
            )
        return _quality(1)

    monkeypatch.setattr(
        type(get_catalog_port()),
        "compute_quality_score",
        score_while_a_later_request_records_its_use,
    )
    try:
        response = await client.get(
            f"/datasets/{dataset.id}/validate/",
            headers={"X-Api-Key": minted.json()["key"]},
        )
        with writer.begin() as conn:
            stored = conn.scalar(select(ApiKey.last_used_at).where(ApiKey.id == key_id))
    finally:
        with writer.begin() as conn:
            conn.execute(
                text("DELETE FROM catalog.api_keys WHERE id = :id"), {"id": key_id}
            )
    assert response.status_code == 200, response.text
    assert stored == newer
