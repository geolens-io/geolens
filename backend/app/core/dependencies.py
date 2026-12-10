from collections.abc import AsyncGenerator

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db.read_snapshot import request_session, run_deferred


async def get_db(request: Request) -> AsyncGenerator[AsyncSession, None]:
    """The request's session: one read-only snapshot for a GET, HEAD or
    ``snapshot_read`` route, a writable session otherwise. Side writes put
    off until the session is closed run after it."""
    # late-bind — a module-scope import would snapshot the dev-DB
    # factory before the test fixture rebinds app.core.db.async_session.
    from app.core.db import async_session

    session = request_session(async_session, request)
    try:
        async with session:
            try:
                yield session
            except Exception:  # broad: session boundary — any handler exception triggers rollback then re-raise
                await session.rollback()
                raise
    finally:
        await run_deferred(session)


def get_client_ip(request: Request) -> str | None:
    """Extract client IP from a FastAPI request."""
    return request.client.host if request.client else None
