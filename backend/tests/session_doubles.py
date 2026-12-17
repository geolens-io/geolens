"""SQLAlchemy doubles for tests that inspect database calls."""

from unittest.mock import MagicMock

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session


def mock_async_session() -> MagicMock:
    """Mock database calls while keeping real session state for SQLAlchemy events."""
    sync = Session()
    return MagicMock(
        spec=AsyncSession,
        sync_session=sync,
        info=sync.info,
        in_nested_transaction=sync.in_nested_transaction,
    )
