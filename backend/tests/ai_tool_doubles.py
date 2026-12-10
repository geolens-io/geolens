"""Doubles for AI tool tests whose sessions and ports are fakes: the tool
reads on the session it is given, with the roles it is given."""

from __future__ import annotations

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock


def read_on_the_given_session(monkeypatch, roles: set[str] | None = None) -> None:
    from app.processing.ai import service as ai_service

    @asynccontextmanager
    async def given_session(session, _user, _port):
        yield session, set(roles or ())

    @asynccontextmanager
    async def no_side_session(**_kwargs):
        yield None

    monkeypatch.setattr(ai_service, "_tool_snapshot", given_session)
    monkeypatch.setattr(ai_service, "side_session", no_side_session)
    monkeypatch.setattr(ai_service, "release_connection", AsyncMock())
    monkeypatch.setattr(
        "app.modules.catalog.search.service.resolve_query_embedding",
        AsyncMock(return_value=None),
    )


def judge_with_the_given_roles(monkeypatch, roles: set[str]) -> None:
    """Chat tools judge access with ``roles`` and keep every layer, without
    re-reading the caller on a fake session."""
    from app.processing.ai import chat_actions

    async def given(_session, _user, layers, _port, **_kwargs):
        return set(roles), layers

    monkeypatch.setattr(chat_actions, "_current_access", given)
