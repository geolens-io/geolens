"""Cache generations: read-through cache keys carry a number writers advance.

A writer advances its family's generation after its data commits, in a short
transaction of its own. A reader reads the generation in its own transaction,
before or in the same snapshot as the data it caches, and puts it in the key.
A fill computed from data older than a write therefore lands under the
generation that write replaced, which no reader asks for once the advance is
visible, whether the store is Redis or one process's memory.

A read request's snapshot session reads the generation once per snapshot:
a new snapshot needs its own, since one from an earlier snapshot could be
newer than its data. Any other session reads it on every call, so a long
transaction sees an advance made after it began.
"""

from __future__ import annotations

import re
from typing import Literal

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db.read_snapshot import is_snapshot_session, run_when_released
from app.platform.cache.tenant import tenant_cache_key

logger = structlog.stdlib.get_logger(__name__)

Family = Literal["catalog", "settings"]
FAMILIES: tuple[Family, ...] = ("catalog", "settings")

_TABLE = "catalog.cache_generations"
_MEMO = "cache_generations"
# A random 62-bit value, as for the revocation generation: a recreated row
# must not repeat a value an earlier entry was stamped with.
_SEED_EXPR = "(floor(random() * 4611686018427387904))::bigint"


_KEY_GENERATION = re.compile(r":g(\d+)(?::tenant:|$)")


def _transaction(session: AsyncSession):
    sync_session = getattr(session, "sync_session", None)
    return sync_session.get_transaction() if sync_session is not None else None


async def cache_generation(session: AsyncSession, family: Family) -> int | None:
    """``family``'s generation as ``session`` sees it, or None when its row is
    missing, in which case nothing may be cached until the row is back."""
    memoize = is_snapshot_session(session)
    transaction = _transaction(session) if memoize else None
    memo = session.info.get(_MEMO) if memoize else None
    if transaction is not None and isinstance(memo, tuple) and memo[0] is transaction:
        return memo[1].get(family)
    rows = (await session.execute(text(f"SELECT name, generation FROM {_TABLE}"))).all()
    generations = {name: int(generation) for name, generation in rows}
    if any(name not in generations for name in FAMILIES):
        await run_when_released(session, _reseed_missing_rows)
    if memoize:
        session.info[_MEMO] = (_transaction(session), generations)
    return generations.get(family)


async def fenced_cache_key(
    session: AsyncSession, family: Family, key: str, *, tenant_scoped: bool = True
) -> str | None:
    """``key`` fenced by ``family``'s current generation, and tenant-scoped
    unless ``tenant_scoped`` is False; None when the caller must skip the
    cache."""
    generation = await cache_generation(session, family)
    if generation is None:
        return None
    fenced = f"{key}:g{generation}"
    return tenant_cache_key(fenced) if tenant_scoped else fenced


def key_generation(key: str) -> int | None:
    """The generation a key from :func:`fenced_cache_key` carries, if any."""
    match = _KEY_GENERATION.search(key)
    return int(match.group(1)) if match else None


def prune_older_generations(ledger: dict[str, float], key: str) -> list[str]:
    """Drop ``ledger`` entries fenced by a generation older than ``key``'s and
    return their keys. No reader asks for them again, so they shouldn't hold
    a slot; the caller deletes their stored values, which would otherwise
    outlive the slots that count them."""
    current = key_generation(key)
    if current is None:
        return []
    dropped = [
        stored
        for stored in ledger
        if (generation := key_generation(stored)) is not None and generation < current
    ]
    for stored in dropped:
        del ledger[stored]
    return dropped


async def advance_cache_generation(family: Family) -> bool:
    """Advance ``family``'s generation on a connection of its own; returns
    whether the advance committed.

    Call after the write it stands for has committed, never inside it: the
    row lock would then serialize every write of the family until commit.
    """
    from app.core.db import engine

    try:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    f"INSERT INTO {_TABLE} (name, generation) "
                    f"VALUES (:name, {_SEED_EXPR}) "
                    "ON CONFLICT (name) DO UPDATE "
                    "SET generation = cache_generations.generation + 1"
                ),
                {"name": family},
            )
    except Exception:  # broad: the write has committed; report, don't undo it
        logger.error("cache_generation_advance_failed", family=family, exc_info=True)
        return False
    return True


async def _reseed_missing_rows() -> None:
    """Recreate deleted generation rows on a connection of their own, so the
    heal outlives a read-only request session."""
    from app.core.db import engine

    try:
        async with engine.begin() as conn:
            for family in FAMILIES:
                await conn.execute(
                    text(
                        f"INSERT INTO {_TABLE} (name, generation) "
                        f"VALUES (:name, {_SEED_EXPR}) ON CONFLICT (name) DO NOTHING"
                    ),
                    {"name": family},
                )
    except Exception:  # broad: the next read retries the heal
        logger.warning("cache_generation_reseed_failed", exc_info=True)
