"""Serialize account writes that claim a user name or email address."""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def lock_account_names(
    db: AsyncSession, *, username: str | None = None, email: str | None = None
) -> None:
    """Hold ``username`` and ``email``, compared case-insensitively, until the
    transaction ends.

    The case-insensitive unique indexes also refuse the second of two such
    writes, but as an IntegrityError the callers don't handle. Taken before the
    ``lower()`` duplicate check, this makes the second writer wait for the
    first and then fail that check with the usual conflict answer.
    """
    claims = [
        (space, value)
        for space, value in (
            ("geolens:account-username:", username),
            ("geolens:account-email:", email),
        )
        if value
    ]
    if not claims:
        return
    # Only the value is lowered, in SQL as the duplicate checks do: lowering it
    # after the prefix can change it (a final sigma under ICU). Postgres
    # evaluates a volatile output column after ORDER BY, so every writer takes
    # the keys in the same order and two claiming the same pair cannot
    # deadlock.
    await db.execute(
        text(
            "SELECT pg_advisory_xact_lock(k) FROM ("
            " SELECT DISTINCT hashtextextended(c.space || lower(c.value), 0) AS k"
            " FROM unnest(CAST(:spaces AS text[]), CAST(:claimed AS text[]))"
            " AS c(space, value)"
            ") AS claimed ORDER BY k"
        ),
        {
            "spaces": [space for space, _ in claims],
            "claimed": [value for _, value in claims],
        },
    )
