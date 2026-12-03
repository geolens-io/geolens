"""At most two file or service previews in flight per account.

With a shared store (``REDIS_URL``) every API worker counts against one sorted
set per account whose members carry an expiry, so a worker that dies holding a
slot frees it when the lease ends. Without one the count is per process, as
the rate-limit buckets are. A store that does not answer admits the preview.
"""

from __future__ import annotations

import asyncio
import enum
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import anyio
import structlog
from fastapi import HTTPException, status

from app.core.async_io import await_draining
from app.platform.ratelimit import STORAGE_SOCKET_TIMEOUT_SECONDS, shared_storage_uri
from app.platform.redis_protocol import REDIS_PROTOCOL

logger = structlog.stdlib.get_logger(__name__)

PREVIEWS_PER_ACCOUNT = 2
RETRY_AFTER_SECONDS = 5
# A preview's ogrinfo may run five minutes after its staged file downloads; a
# preview that outlives the lease only stops counting against the cap.
SLOT_LEASE_SECONDS = 600
STORE_COOLDOWN_SECONDS = 5.0
_KEY_PREFIX = "geolens:preview-slots:"

# Expire, count and add in one step so two workers cannot both take the last slot.
_TAKE = """
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', ARGV[1])
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[2]) then
    return 0
end
redis.call('ZADD', KEYS[1], ARGV[1] + ARGV[3], ARGV[4])
redis.call('PEXPIRE', KEYS[1], ARGV[3])
return 1
"""


class Take(enum.Enum):
    HELD = "held"
    BUSY = "busy"
    # Admitted without a call to the store, which is cooling down.
    UNCOUNTED = "uncounted"
    # The call failed, so the store may hold the token with no reply to say so.
    UNKNOWN = "unknown"


def preview_busy_error() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail="Too many previews are running for this account; retry shortly",
        headers={"Retry-After": str(RETRY_AFTER_SECONDS), "Cache-Control": "no-store"},
    )


class LocalPreviewSlots:
    """Slots counted in this process. No await between check and take."""

    def __init__(self) -> None:
        self._held: dict[str, int] = {}

    async def take(self, account: str, token: str) -> Take:
        held = self._held.get(account, 0)
        if held >= PREVIEWS_PER_ACCOUNT:
            return Take.BUSY
        self._held[account] = held + 1
        return Take.HELD

    def owes_return(self, taken: Take) -> bool:
        return taken is Take.HELD

    async def give_back(self, account: str, token: str) -> None:
        held = self._held.get(account, 0) - 1
        if held > 0:
            self._held[account] = held
        else:
            self._held.pop(account, None)


class SharedPreviewSlots:
    """Slots every worker sees, keyed by a token unique to each take.

    A failure arms a cooldown during which previews are admitted without a
    call, so a store that drops packets costs one socket timeout per cooldown
    rather than one per preview.
    """

    def __init__(
        self, client: Any, cooldown_seconds: float = STORE_COOLDOWN_SECONDS
    ) -> None:
        self._client = client
        self._take = client.register_script(_TAKE)
        self._cooldown_seconds = cooldown_seconds
        self._retry_after = 0.0
        self._unavailable_logged = False

    async def take(self, account: str, token: str) -> Take:
        if self._cooling_down():
            return Take.UNCOUNTED
        now_ms = int(time.time() * 1000)
        try:
            taken = await self._take(
                keys=[_KEY_PREFIX + account],
                args=[now_ms, PREVIEWS_PER_ACCOUNT, SLOT_LEASE_SECONDS * 1000, token],
            )
        except Exception as exc:  # broad: any client or transport error admits
            self._degraded(exc)
            return Take.UNKNOWN
        self._recovered()
        return Take.HELD if taken else Take.BUSY

    def owes_return(self, taken: Take) -> bool:
        """Removing an absent token is harmless, so a take that may have landed is undone.

        Even inside the cooldown its own failure started: a quick preview ends
        there, and nothing else would remove the token before its lease ends.
        """
        return taken in (Take.HELD, Take.UNKNOWN)

    async def give_back(self, account: str, token: str) -> None:
        try:
            await self._client.zrem(_KEY_PREFIX + account, token)
        except Exception as exc:  # broad: the lease frees a slot this call missed
            self._degraded(exc)

    def _cooling_down(self) -> bool:
        return time.monotonic() < self._retry_after

    def _degraded(self, exc: BaseException) -> None:
        self._retry_after = time.monotonic() + self._cooldown_seconds
        if self._unavailable_logged:
            return
        self._unavailable_logged = True
        # The type only: a client error can name the store's address.
        logger.warning(
            "preview_slot_store_unavailable",
            error=type(exc).__name__,
            consequence="previews run without the per-account cap",
        )

    def _recovered(self) -> None:
        if self._unavailable_logged:
            self._unavailable_logged = False
            logger.info("preview_slot_store_recovered")


_slots: LocalPreviewSlots | SharedPreviewSlots | None = None


def _build_slots() -> LocalPreviewSlots | SharedPreviewSlots:
    uri = shared_storage_uri()
    if uri is None:
        return LocalPreviewSlots()
    import redis.asyncio

    client = redis.asyncio.Redis.from_url(
        uri,
        decode_responses=True,
        protocol=REDIS_PROTOCOL,
        socket_timeout=STORAGE_SOCKET_TIMEOUT_SECONDS,
        socket_connect_timeout=STORAGE_SOCKET_TIMEOUT_SECONDS,
    )
    return SharedPreviewSlots(client)


def get_preview_slots() -> LocalPreviewSlots | SharedPreviewSlots:
    """The process's slot counter, built on first use."""
    global _slots
    if _slots is None:
        _slots = _build_slots()
    return _slots


async def _return_slot(
    slots: LocalPreviewSlots | SharedPreviewSlots, account: str, token: str, taken: Take
) -> None:
    if slots.owes_return(taken):
        with anyio.CancelScope(shield=True):
            await await_draining(slots.give_back(account, token))


@asynccontextmanager
async def preview_slot(account_id: object) -> AsyncIterator[None]:
    """Hold one of the account's preview slots for the body; 429 when all are held.

    The slot is returned on every exit, a cancelled request included. Store
    calls finish before a cancellation propagates, from an AnyIO scope or a
    native ``Task.cancel()``, so neither can leave a token behind.
    """
    slots = get_preview_slots()
    account = str(account_id)
    token = uuid.uuid4().hex
    taking = asyncio.ensure_future(slots.take(account, token))
    try:
        with anyio.CancelScope(shield=True):
            await await_draining(taking)
    except asyncio.CancelledError:
        await _return_slot(slots, account, token, taking.result())
        raise
    taken = taking.result()
    if taken is Take.BUSY:
        raise preview_busy_error()
    try:
        yield
    finally:
        await _return_slot(slots, account, token, taken)
