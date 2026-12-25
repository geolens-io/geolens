"""The chat's refusal sentences still match the ones the frontend tells apart."""

import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.processing.ai import router

CHAT_ERROR = Path(__file__).resolve().parents[2] / "frontend/src/lib/chat-error.ts"
USER = SimpleNamespace(id="u")


def _pattern_for(key: str) -> str:
    if not CHAT_ERROR.is_file():
        pytest.skip("frontend tree not present in this checkout")
    source = CHAT_ERROR.read_text(encoding="utf-8")
    match = re.search(rf"/(\^[^/]+)/\.test\(detail\)\) return '[^']*{key}'", source)
    assert match, key
    return match[1]


@pytest.mark.anyio
async def test_daily_budget_sentence(monkeypatch):
    monkeypatch.setattr(
        router,
        "MAX_AI_TOKENS_PER_USER_PER_DAY",
        SimpleNamespace(get=AsyncMock(return_value=1)),
    )
    with pytest.raises(HTTPException) as refused:
        await router._check_ai_budget(AsyncMock(scalar=AsyncMock(return_value=5)), USER)
    assert re.match(_pattern_for("errorDailyLimit"), refused.value.detail)


@pytest.mark.anyio
async def test_disabled_by_administrator_sentence(monkeypatch):
    monkeypatch.setattr(
        router, "AI_ENABLED", SimpleNamespace(get=AsyncMock(return_value=False))
    )
    with pytest.raises(HTTPException) as refused:
        await router._check_ai_available(AsyncMock())
    assert re.match(_pattern_for("aiDisabled"), refused.value.detail)


@pytest.mark.anyio
async def test_requests_in_progress_sentence(monkeypatch):
    monkeypatch.setattr(router, "_check_ai_budget", AsyncMock(return_value=1))
    monkeypatch.setattr(router, "_claim_in_flight_slot", AsyncMock(return_value=None))
    with pytest.raises(HTTPException) as refused:
        await anext(router.enforce_ai_token_budget(USER, AsyncMock()))
    assert re.match(_pattern_for("errorInProgress"), refused.value.detail)
