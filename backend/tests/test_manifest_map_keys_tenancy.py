"""Map manifest keys are unique per tenant: applies, lookups, locks and rows."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from unittest.mock import patch

import pytest
import sqlalchemy as sa
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import selectinload
from sqlalchemy.pool import NullPool

from app.core.db.tenant_session import current_tenant_var, install_tenant_session_hook
from app.core.identity import IdentitySnapshot
from app.modules.auth.models import Group, User
from app.modules.catalog.maps import manifest_apply
from app.modules.catalog.maps.manifest_keys import lock_map_key
from app.modules.catalog.maps.manifest_sharing import lock_entry_groups
from app.modules.catalog.maps.models import Map, MapGroupGrant
from app.processing.ingest.manifest_reservation import lock_manifest_key
from app.processing.ingest.manifest_schemas import ManifestApplyRequest
from app.processing.ingest.manifest_service import apply_manifest
from tests.factories import create_dataset
from tests.test_manifest_maps_dry_run import _body, _codes, _http_request, _layer, _map

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.rls,
    pytest.mark.xdist_group("tenancy_global_state"),
]

_KEY = "parks-map"


class _Tenants:
    """Sessions in one tenant's context that bypass row policies, as the test
    role does, so a lookup that leaves the tenant out finds both tenants'
    rows."""

    def __init__(self, ctx, sessions) -> None:
        self.ctx = ctx
        self._sessions = sessions

    @asynccontextmanager
    async def session(self, tenant: str):
        token = current_tenant_var.set(tenant)
        try:
            async with self._sessions() as session:
                yield session
        finally:
            current_tenant_var.reset(token)

    async def publish(self, tenant: str, user_id: str, name: str, **fields):
        """Apply one map under ``_KEY`` with a layer on a dataset of the user's."""
        async with self.session(tenant) as session:
            user = IdentitySnapshot.of(
                await session.get(
                    User, uuid.UUID(user_id), options=[selectinload(User.roles)]
                )
            )
            dataset = await create_dataset(
                session, created_by=user.id, visibility="private"
            )
            await session.commit()
            entry = _map(_KEY, _layer(dataset_id=str(dataset.id)), name=name, **fields)
            response = await apply_manifest(
                session,
                ManifestApplyRequest.model_validate(_body(entry, dry_run=False)),
                user,
                _http_request(),
            )
            [result] = response.maps
            return result

    async def keyed_maps(self) -> dict[str, tuple[uuid.UUID, str]]:
        async with self._sessions() as session:
            rows = await session.execute(
                select(Map.tenant_id, Map.id, Map.name).where(Map.manifest_key == _KEY)
            )
            return {str(tenant): (map_id, name) for tenant, map_id, name in rows}


@pytest.fixture
async def tenants(test_db_session, multi_tenant_rls):
    """Both seeded users as editors, each in their own tenant. The session
    fixture comes first: it seeds the roles."""
    ctx = multi_tenant_rls
    engine = create_async_engine(ctx.db_url, poolclass=NullPool)
    install_tenant_session_hook(engine)
    try:
        async with engine.begin() as conn:
            await conn.execute(
                sa.text(
                    "INSERT INTO catalog.user_roles (user_id, role_id) "
                    "SELECT u.id, r.id FROM catalog.users u, catalog.roles r "
                    "WHERE u.id = ANY(:users) AND r.name = 'editor'"
                ),
                {"users": [ctx.user_a_id, ctx.user_b_id]},
            )
        yield _Tenants(ctx, async_sessionmaker(engine, expire_on_commit=False))
    finally:
        async with engine.begin() as conn:
            for table in ("maps", "records", "groups"):
                await conn.execute(
                    sa.text(f"DELETE FROM catalog.{table} WHERE tenant_id = ANY(:t)"),
                    {"t": [ctx.tenant_a, ctx.tenant_b]},
                )
        await engine.dispose()


async def test_two_tenants_publish_and_update_their_own_map_under_one_key(tenants):
    ctx = tenants.ctx

    first = await tenants.publish(ctx.tenant_a, ctx.user_a_id, "Parks A")
    second = await tenants.publish(ctx.tenant_b, ctx.user_b_id, "Parks B")

    assert (first.action, second.action) == ("create", "create")
    assert await tenants.keyed_maps() == {
        ctx.tenant_a: (first.map_id, "Parks A"),
        ctx.tenant_b: (second.map_id, "Parks B"),
    }

    again = await tenants.publish(ctx.tenant_a, ctx.user_a_id, "Parks A, later")
    assert (again.action, again.map_id) == ("update", first.map_id)
    again = await tenants.publish(ctx.tenant_b, ctx.user_b_id, "Parks B, later")
    assert (again.action, again.map_id) == ("update", second.map_id)
    assert await tenants.keyed_maps() == {
        ctx.tenant_a: (first.map_id, "Parks A, later"),
        ctx.tenant_b: (second.map_id, "Parks B, later"),
    }


async def test_a_second_owner_in_the_tenant_cannot_take_a_key(tenants):
    ctx = tenants.ctx
    async with tenants.session(ctx.tenant_a) as session:
        colleague = User(username=f"colleague-{uuid.uuid4().hex[:8]}", status="active")
        session.add(colleague)
        await session.flush()
        theirs = Map(name="Theirs", created_by=colleague.id, manifest_key=_KEY)
        session.add(theirs)
        await session.commit()
    try:
        refused = await tenants.publish(ctx.tenant_a, ctx.user_a_id, "Mine")

        assert (refused.action, refused.map_id) == ("error", None)
        assert _codes(refused) == [("A050", "error", None)]
        async with tenants.session(ctx.tenant_a) as session:
            session.add(Map(name="Mine", manifest_key=_KEY))
            with pytest.raises(IntegrityError, match="uq_maps_manifest_key_tenant"):
                await session.commit()
        assert await tenants.keyed_maps() == {ctx.tenant_a: (theirs.id, "Theirs")}
    finally:
        async with tenants.session(ctx.tenant_a) as session:
            await session.execute(sa.delete(Map).where(Map.id == theirs.id))
            await session.execute(sa.delete(User).where(User.id == colleague.id))
            await session.commit()


async def test_a_key_taken_in_the_tenant_before_the_insert_answers_a050(tenants):
    """A writer that doesn't hold the key's lock can still win the insert."""
    ctx = tenants.ctx
    real = manifest_apply._refuse_unreadable_layers

    async def after_another_map_takes_the_key(*args):
        async with tenants.session(ctx.tenant_a) as other:
            other.add(Map(name="First", manifest_key=_KEY))
            await other.commit()
        await real(*args)

    with patch.object(
        manifest_apply, "_refuse_unreadable_layers", after_another_map_takes_the_key
    ):
        lost = await tenants.publish(ctx.tenant_a, ctx.user_a_id, "Second")

    assert (lost.action, lost.map_id) == ("error", None)
    assert _codes(lost) == [("A050", "error", None)]
    [(_, name)] = (await tenants.keyed_maps()).values()
    assert name == "First"


@pytest.mark.parametrize("lock", [lock_map_key, lock_manifest_key])
async def test_a_key_lock_holds_only_its_own_tenant(tenants, lock):
    ctx = tenants.ctx
    async with tenants.session(ctx.tenant_a) as holder:
        await lock(holder, _KEY)

        async with tenants.session(ctx.tenant_b) as other:
            await other.execute(sa.text("SET LOCAL lock_timeout = '500ms'"))
            await lock(other, _KEY)
        async with tenants.session(ctx.tenant_a) as same:
            await same.execute(sa.text("SET LOCAL lock_timeout = '500ms'"))
            with pytest.raises(DBAPIError, match="lock timeout"):
                await lock(same, _KEY)


async def test_an_entrys_group_lock_leaves_another_tenants_groups_alone(tenants):
    ctx = tenants.ctx
    async with tenants.session(ctx.tenant_a) as holder:
        group = Group(name="Field crew")
        shared = Map(name="Shared", visibility="restricted", manifest_key=_KEY)
        holder.add_all([group, shared])
        await holder.flush()
        holder.add(MapGroupGrant(map_id=shared.id, group_id=group.id))
        await holder.commit()
        await holder.execute(
            select(Group.id).where(Group.id == group.id).with_for_update()
        )
        entry = ManifestApplyRequest.model_validate(
            _body(_map(_KEY, groups=[], visibility="private"))
        ).maps[0]

        async with tenants.session(ctx.tenant_b) as other:
            await other.execute(sa.text("SET LOCAL lock_timeout = '500ms'"))
            await lock_entry_groups(other, entry)
        async with tenants.session(ctx.tenant_a) as same:
            await same.execute(sa.text("SET LOCAL lock_timeout = '500ms'"))
            with pytest.raises(DBAPIError, match="lock timeout"):
                await lock_entry_groups(same, entry)
