"""``clean_tables`` removes what a failed test left and reports what it cannot."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import event, func, select, text
from sqlalchemy.exc import DBAPIError, ProgrammingError

import app.core.db as db_module
from app.modules.catalog.collections.models import Collection
from tests.conftest import truncate_catalog_tables

pytestmark = pytest.mark.anyio


async def _collections(session) -> int:
    return await session.scalar(select(func.count()).select_from(Collection))


async def test_catalog_cleanup_uses_one_cascade(test_db_session) -> None:
    test_db_session.add(Collection(name="batched-cleanup"))
    await test_db_session.commit()
    assert await _collections(test_db_session) > 0

    statements = 0

    def count_statement(*args):
        nonlocal statements
        statements += 1

    engine = test_db_session.bind.sync_engine
    event.listen(engine, "before_cursor_execute", count_statement)
    try:
        await truncate_catalog_tables(test_db_session)
    finally:
        event.remove(engine, "before_cursor_execute", count_statement)

    assert await _collections(test_db_session) == 0
    assert statements == 2  # Set the lock timeout and truncate once.


async def test_rows_are_removed_after_the_session_failed_mid_transaction(
    test_db_session,
) -> None:
    test_db_session.add(Collection(name="left-behind"))
    await test_db_session.commit()
    with pytest.raises(ProgrammingError):
        await test_db_session.execute(text("SELECT * FROM catalog.no_such_table"))

    await truncate_catalog_tables(test_db_session)

    assert await _collections(test_db_session) == 0


async def test_a_blocked_truncate_raises_instead_of_leaving_rows_silently(
    test_db_session,
) -> None:
    test_db_session.add(Collection(name="held"))
    await test_db_session.commit()
    async with db_module.async_session() as holder:
        await holder.execute(select(Collection).with_for_update())

        # The outer bound makes a dropped lock timeout fail fast, not hang.
        with pytest.raises(DBAPIError, match="lock timeout"):
            await asyncio.wait_for(
                truncate_catalog_tables(test_db_session, lock_timeout="200ms"),
                timeout=10,
            )

        await holder.rollback()

    await truncate_catalog_tables(test_db_session)
    assert await _collections(test_db_session) == 0
