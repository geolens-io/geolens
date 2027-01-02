"""Migration 0122 makes a map's manifest key unique per tenant."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy.exc import IntegrityError

from tests.alembic_helpers import (
    enterprise_migrations_present,
    fresh_query,
    run_alembic,
)

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.skipif(
        enterprise_migrations_present(),
        reason="OSS migration roundtrip; multi-head under an enterprise overlay.",
    ),
]

_BELOW = "0121_workspace_export_history"
_OLD = {"uq_maps_manifest_key"}
_NEW = {"uq_maps_manifest_key_global", "uq_maps_manifest_key_tenant"}


@pytest.fixture
async def key(test_db_session):
    """A key no other map has; its maps are deleted and the schema is at head
    afterwards."""
    # A transaction left open stalls the CREATE INDEX CONCURRENTLY of 0123.
    await test_db_session.commit()
    value = f"mig-{uuid.uuid4().hex}"
    yield value
    await fresh_query(
        "DELETE FROM catalog.maps WHERE manifest_key LIKE :keys", {"keys": f"{value}%"}
    )
    up = run_alembic("upgrade", "head")
    assert up.returncode == 0, up.stderr


async def _add_map(key: str, tenant: uuid.UUID | None) -> None:
    await fresh_query(
        "INSERT INTO catalog.maps (name, manifest_key, tenant_id) "
        "VALUES ('Parks', :key, CAST(:tenant AS uuid))",
        {"key": key, "tenant": None if tenant is None else str(tenant)},
    )


async def _indexes() -> set[str]:
    rows = await fresh_query(
        "SELECT indexname FROM pg_indexes WHERE schemaname = 'catalog' "
        "AND indexname LIKE 'uq_maps_manifest_key%'"
    )
    return {row[0] for row in rows}


async def _keys(key: str) -> list[str]:
    rows = await fresh_query(
        "SELECT manifest_key FROM catalog.maps WHERE manifest_key LIKE :keys "
        "ORDER BY manifest_key",
        {"keys": f"{key}%"},
    )
    return [row[0] for row in rows]


async def test_the_upgrade_keeps_keyed_maps_and_scopes_their_keys(key):
    tenant = uuid.uuid4()
    down = run_alembic("downgrade", _BELOW)
    assert down.returncode == 0, down.stderr
    assert await _indexes() == _OLD
    await _add_map(key, None)
    await _add_map(f"{key}-tenant", tenant)

    up = run_alembic("upgrade", "head")

    assert up.returncode == 0, up.stderr
    assert await _indexes() == _NEW
    assert await _keys(key) == [key, f"{key}-tenant"]
    await _add_map(f"{key}-tenant", uuid.uuid4())
    for taken, owner in ((key, None), (f"{key}-tenant", tenant)):
        with pytest.raises(IntegrityError, match="uq_maps_manifest_key"):
            await _add_map(taken, owner)


async def test_the_downgrade_fails_while_two_tenants_share_a_key(key):
    await _add_map(key, uuid.uuid4())
    await _add_map(key, uuid.uuid4())

    down = run_alembic("downgrade", _BELOW)

    assert down.returncode != 0
    assert 'could not create unique index "uq_maps_manifest_key"' in down.stderr
    assert await _indexes() == _NEW
    assert await _keys(key) == [key, key]
