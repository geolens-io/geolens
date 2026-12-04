"""AI map generation needs ``edit_metadata`` as well as ``use_ai_chat``, checked before any provider call or budget read."""

import copy
import uuid

import pytest
from httpx import AsyncClient

from app.core.permissions import DEFAULT_ROLE_PERMISSIONS
from app.processing.ai import router as ai_router

ROUTES = ["/ai/generate-map/", "/ai/generate-map/stream/"]


@pytest.fixture
def ai_calls(monkeypatch) -> list[str]:
    """Stub the provider, availability and budget steps, recording each call."""
    calls: list[str] = []

    async def available(_db):
        calls.append("available")

    async def budget(_db, _user):
        calls.append("budget")
        return 0

    async def generate(*args, **kwargs):
        calls.append("provider")
        return {
            "map_id": str(uuid.uuid4()),
            "map_name": "Generated",
            "explanation": "",
            "datasets_used": [],
        }

    async def stream(*args, **kwargs):
        calls.append("provider")
        yield {"type": "done"}

    monkeypatch.setattr(ai_router, "_check_ai_available", available)
    monkeypatch.setattr(ai_router, "_check_ai_budget", budget)
    monkeypatch.setattr(ai_router, "generate_map_from_prompt", generate)
    monkeypatch.setattr(ai_router, "stream_generate_map", stream)
    return calls


@pytest.mark.parametrize("route", ROUTES)
async def test_a_role_with_ai_chat_but_not_edit_metadata_is_refused(
    client: AsyncClient,
    viewer_auth_header: dict,
    monkeypatch,
    ai_calls: list[str],
    route: str,
):
    matrix = copy.deepcopy(DEFAULT_ROLE_PERMISSIONS)
    matrix["viewer"]["use_ai_chat"] = True
    assert matrix["viewer"]["edit_metadata"] is False

    async def effective(_db):
        return matrix

    monkeypatch.setattr(
        "app.modules.auth.permissions.get_effective_permissions", effective
    )

    resp = await client.post(
        route, json={"prompt": "Show me parks"}, headers=viewer_auth_header
    )

    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"] == "Missing permission: edit_metadata"
    assert ai_calls == []


@pytest.mark.parametrize("route", ROUTES)
async def test_an_editor_still_generates_a_map(
    client: AsyncClient, editor_auth_header: dict, ai_calls: list[str], route: str
):
    resp = await client.post(
        route, json={"prompt": "Show me parks"}, headers=editor_auth_header
    )

    assert resp.status_code == 200, resp.text
    assert "provider" in ai_calls
