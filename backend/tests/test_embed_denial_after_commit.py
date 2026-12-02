"""An embed token's cache denial follows its revocation's commit.

A revocation that never commits must leave no denial behind, and a committed
one must refuse every validation that starts after the commit, whether or not
the denial reaches the cache.
"""

from __future__ import annotations

import hashlib
import uuid
from contextlib import contextmanager
from unittest.mock import patch

import pytest
from httpx import AsyncClient
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.core.db as db_module
from app.core.config import settings
from app.modules.catalog.maps import service_links
from app.modules.embed_tokens.service import (
    create_embed_token,
    revoke_embed_tokens_by_map,
    validate_embed_token_access,
)
from app.platform.cache import init_cache
from app.platform.cache.provider import get_cache
from app.platform.cache.revocation import current_revocation_generation
from tests.factories import get_user_id
from tests.test_api_key_scope_875 import _remove_keys_minted_by_the_test  # noqa: F401
from tests.test_embed_revocation_by_map import _setup_map_with_layer
from tests.test_manifest_maps_apply import _apply, _dataset
from tests.test_manifest_maps_dry_run import _admin
from tests.test_map_group_sharing import OPT_IN, layered, owned  # noqa: F401
from tests.test_map_link_revocation_order import (
    _mint,
    _narrowable,
    _published_map,
    _share_blocking_map,
    _state,
)

pytestmark = pytest.mark.anyio

_DENIAL = {"is_valid": False}


class _CommitLost(Exception):
    """Stands in for a connection that drops while the commit is sent."""


async def _minted(session) -> tuple[uuid.UUID, uuid.UUID, str]:
    """A map with an embed token validated once, so its acceptance is cached:
    the map's id, the dataset the token is scoped to and its raw value."""
    init_cache()
    owner_id = await get_user_id(session, settings.geolens_admin_username)
    dataset_id, map_obj, _ = await _setup_map_with_layer(session, created_by=owner_id)
    _, raw = await create_embed_token(session, map_obj.id, owner_id)
    await session.commit()
    assert await validate_embed_token_access(raw, dataset_id, session)
    return map_obj.id, dataset_id, raw


async def _cached(raw: str) -> dict | None:
    key = f"embed_token:{hashlib.sha256(raw.encode()).hexdigest()}"
    return await get_cache().get(key)


async def _validates(raw: str, dataset_id: uuid.UUID) -> bool:
    """What another worker decides: a session of its own, the shared cache."""
    async with db_module.async_session() as other:
        return await validate_embed_token_access(raw, dataset_id, other)


@contextmanager
def _lost_commits(session):
    """Yields a coroutine function that makes a session's next database commit
    fail before it is sent. Covers every session on ``session``'s engine."""
    engine = session.bind.sync_engine
    doomed: list = []

    def fail(connection) -> None:
        if connection in doomed:
            doomed.remove(connection)
            # Dropping the connection ends its transaction on the server, as
            # a real lost connection does; a pooled one would keep it open.
            connection.invalidate()
            raise _CommitLost()

    async def lose_next_commit(of) -> None:
        doomed.append((await of.connection()).sync_connection)

    event.listen(engine, "commit", fail)
    try:
        yield lose_next_commit
    finally:
        event.remove(engine, "commit", fail)


@contextmanager
def _commit_lost_after_a_revocation(session):
    """Fail the commit of whichever session next revokes a map's embed tokens."""
    revoke = service_links.revoke_embed_tokens_by_map

    with _lost_commits(session) as lose_next_commit:

        async def revoke_then_doom(revoker, map_id):
            revoked = await revoke(revoker, map_id)
            assert revoked, "the write under test revoked nothing"
            await lose_next_commit(revoker)
            return revoked

        with patch.object(
            service_links, "revoke_embed_tokens_by_map", revoke_then_doom
        ):
            yield


async def _commit_something_else(session) -> None:
    await session.execute(text("SELECT 1"))
    await session.commit()


async def test_a_rolled_back_revocation_leaves_the_token_valid(
    test_db_session, clean_tables
):
    map_id, dataset_id, raw = await _minted(test_db_session)

    assert await revoke_embed_tokens_by_map(test_db_session, map_id) == 1
    await test_db_session.rollback()
    # The session lives on: a later commit owes the cache nothing.
    await _commit_something_else(test_db_session)

    assert (await _cached(raw))["is_valid"] is True
    assert await _validates(raw, dataset_id)


async def test_a_revocation_whose_commit_fails_leaves_the_token_valid(
    test_db_session, clean_tables
):
    map_id, dataset_id, raw = await _minted(test_db_session)

    assert await revoke_embed_tokens_by_map(test_db_session, map_id) == 1
    with _lost_commits(test_db_session) as lose_next_commit:
        await lose_next_commit(test_db_session)
        with pytest.raises(_CommitLost):
            await test_db_session.commit()
    await test_db_session.rollback()
    await _commit_something_else(test_db_session)

    assert (await _cached(raw))["is_valid"] is True
    assert await _validates(raw, dataset_id)


async def test_a_session_closed_on_a_revocation_leaves_the_token_valid(
    test_db_session, clean_tables
):
    map_id, dataset_id, raw = await _minted(test_db_session)

    async with db_module.async_session() as abandoned:
        assert await revoke_embed_tokens_by_map(abandoned, map_id) == 1

    assert (await _cached(raw))["is_valid"] is True
    assert await _validates(raw, dataset_id)


@pytest.mark.parametrize("released_inner", [False, True])
async def test_a_revocation_rolled_back_to_a_savepoint_leaves_the_token_valid(
    test_db_session, clean_tables, released_inner
):
    """The transaction around the savepoint commits; the revocation is not in
    it, also when a savepoint inside the rolled-back one was released."""
    map_id, dataset_id, raw = await _minted(test_db_session)

    savepoint = await test_db_session.begin_nested()
    if released_inner:
        async with test_db_session.begin_nested():
            assert await revoke_embed_tokens_by_map(test_db_session, map_id) == 1
    else:
        assert await revoke_embed_tokens_by_map(test_db_session, map_id) == 1
    await savepoint.rollback()
    await test_db_session.commit()

    assert (await _cached(raw))["is_valid"] is True
    assert await _validates(raw, dataset_id)


async def test_a_revocation_in_a_released_savepoint_is_denied_at_the_commit(
    test_db_session, clean_tables
):
    map_id, dataset_id, raw = await _minted(test_db_session)

    async with test_db_session.begin_nested():
        assert await revoke_embed_tokens_by_map(test_db_session, map_id) == 1
    assert (await _cached(raw))["is_valid"] is True, (
        "the denial was written at the savepoint's release, before the commit"
    )
    await test_db_session.commit()

    assert await _cached(raw) == _DENIAL
    assert not await _validates(raw, dataset_id)


@pytest.mark.parametrize("cache_down", [False, True])
async def test_a_committed_revocation_refuses_the_token(
    test_db_session, clean_tables, cache_down
):
    """Also when the cache takes no denial and keeps the token's acceptance."""
    map_id, dataset_id, raw = await _minted(test_db_session)
    cache = get_cache()

    async def unreachable(*args, **kwargs):
        raise ConnectionError("cache unreachable")

    assert await revoke_embed_tokens_by_map(test_db_session, map_id) == 1
    assert (await _cached(raw))["is_valid"] is True
    if cache_down:
        with patch.object(cache, "set_authoritative", unreachable):
            await test_db_session.commit()
        assert (await _cached(raw))["is_valid"] is True
    else:
        await test_db_session.commit()
        assert await _cached(raw) == _DENIAL

    assert not await _validates(raw, dataset_id)


@pytest.mark.parametrize("cache_down", [False, True])
async def test_a_token_is_refused_between_the_commit_and_the_denial(
    test_db_session, clean_tables, cache_down
):
    """Another worker validates after the commit and before the denial's
    write: the cache still holds the acceptance, from an older generation."""
    map_id, dataset_id, raw = await _minted(test_db_session)
    cache = get_cache()
    write_denial = cache.set_authoritative
    in_the_window: dict = {}

    async def validate_then_write(key, value, ttl=300):
        stale = await _cached(raw)
        async with db_module.async_session() as other:
            in_the_window["generation"] = await current_revocation_generation(other)
        in_the_window["cached"] = stale
        in_the_window["validates"] = await _validates(raw, dataset_id)
        if cache_down:
            raise ConnectionError("cache unreachable")
        await write_denial(key, value, ttl)

    assert await revoke_embed_tokens_by_map(test_db_session, map_id) == 1
    with patch.object(cache, "set_authoritative", validate_then_write):
        await test_db_session.commit()

    assert in_the_window["cached"]["is_valid"] is True
    assert in_the_window["cached"]["generation"] != in_the_window["generation"]
    assert in_the_window["validates"] is False
    assert not await _validates(raw, dataset_id)


async def test_a_map_save_whose_commit_fails_keeps_its_embed_token(
    client: AsyncClient,
    layered,  # noqa: F811
    test_db_session,
):
    await _narrowable(client, layered, "public")
    map_id = uuid.UUID(layered["map"])
    token_id, raw, dataset_id = await _mint(
        test_db_session, map_id, uuid.UUID(layered["owner_id"])
    )
    narrowing = {
        "json": {"visibility": "private"},
        "headers": {**layered["owner"], **OPT_IN},
    }

    with _commit_lost_after_a_revocation(test_db_session), pytest.raises(_CommitLost):
        await client.put(f"/maps/{map_id}", **narrowing)

    assert await _state(test_db_session, raw, dataset_id, token_id) == (True, True)

    saved = await client.put(f"/maps/{map_id}", **narrowing)

    assert saved.status_code == 200, saved.text
    assert await _state(test_db_session, raw, dataset_id, token_id) == (False, False)


async def test_a_manifest_map_whose_commit_fails_keeps_its_embed_token(
    test_db_session, clean_tables
):
    """The apply rolls the map back and goes on using the session."""
    admin = await _admin(test_db_session)
    parks = await _dataset(test_db_session, admin.id)
    entry, map_id = await _published_map(test_db_session, parks)
    token_id, raw, _ = await _mint(test_db_session, map_id, admin.id)
    entry = {**entry, "visibility": "private"}

    with _commit_lost_after_a_revocation(test_db_session):
        [failed] = (await _apply(test_db_session, admin, entry)).maps
    await _commit_something_else(test_db_session)

    assert failed.action == "error", failed
    assert await _state(test_db_session, raw, parks, token_id) == (True, True)

    [applied] = (await _apply(test_db_session, admin, entry)).maps

    assert applied.action == "update", applied
    assert await _state(test_db_session, raw, parks, token_id) == (False, False)


async def test_a_story_share_whose_commit_fails_keeps_the_maps_embed_token(
    layered,  # noqa: F811
    test_db_session,
):
    map_id = uuid.UUID(layered["map"])
    token_id, raw, dataset_id = await _mint(
        test_db_session, map_id, uuid.UUID(layered["owner_id"])
    )

    with _commit_lost_after_a_revocation(test_db_session):
        await _share_blocking_map(test_db_session, layered, None)
        with pytest.raises(_CommitLost):
            await test_db_session.commit()
    await test_db_session.rollback()

    assert await _state(test_db_session, raw, dataset_id, token_id) == (True, True)

    await _share_blocking_map(test_db_session, layered, None)
    await test_db_session.commit()

    assert await _state(test_db_session, raw, dataset_id, token_id) == (False, False)


async def test_a_lost_commit_leaves_no_transaction_on_a_pooled_connection(
    test_db_session,
):
    """On a single-connection pool a lost commit's locks are released at the
    close, and the next session's commit has nothing of the lost one to keep."""
    lock = 4242424242
    url = test_db_session.bind.sync_engine.url
    pooled = create_async_engine(url, pool_size=1, max_overflow=0)
    sessions = async_sessionmaker(pooled, expire_on_commit=False)

    async def lock_is_held() -> bool:
        async with test_db_session.bind.connect() as other:
            free = (
                await other.execute(text(f"SELECT pg_try_advisory_lock({lock})"))
            ).scalar()
            if free:
                await other.execute(text(f"SELECT pg_advisory_unlock({lock})"))
            return not free

    try:
        async with sessions() as session:
            with _lost_commits(session) as lose:
                await session.execute(text(f"SELECT pg_advisory_xact_lock({lock})"))
                await lose(session)
                with pytest.raises(_CommitLost):
                    await session.commit()

        assert not await lock_is_held()
        async with sessions() as later:
            await later.execute(text("SELECT 1"))
            await later.commit()
        assert not await lock_is_held()
    finally:
        await pooled.dispose()
