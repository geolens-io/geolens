"""The popup_media_loading setting: default, validation, writers and public read."""

import pytest
from httpx import AsyncClient

from app.modules.settings.schemas import validate_popup_media_loading


async def _reset(client: AsyncClient, headers: dict) -> None:
    await client.post(
        "/settings/reset/", json={"keys": ["popup_media_loading"]}, headers=headers
    )


@pytest.mark.anyio
async def test_anonymous_reads_the_default(client: AsyncClient):
    resp = await client.get("/settings/feature-flags/")
    assert resp.status_code == 200
    assert resp.json()["popup_media_loading"] == "auto"


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["ask", "always", "auto"])
async def test_admin_value_reaches_anonymous_readers(
    client: AsyncClient, admin_auth_header: dict, mode: str
):
    try:
        put = await client.put(
            "/settings/",
            json={"settings": {"popup_media_loading": mode}},
            headers=admin_auth_header,
        )
        assert put.status_code == 200
        resp = await client.get("/settings/feature-flags/")
        assert resp.json()["popup_media_loading"] == mode
    finally:
        await _reset(client, admin_auth_header)


@pytest.mark.anyio
@pytest.mark.parametrize("bad", ["never", "", "ASK", 1, None])
async def test_unknown_mode_is_rejected(
    client: AsyncClient, admin_auth_header: dict, bad: object
):
    resp = await client.put(
        "/settings/",
        json={"settings": {"popup_media_loading": bad}},
        headers=admin_auth_header,
    )
    assert resp.status_code == 422


@pytest.mark.anyio
async def test_only_an_admin_can_change_it(
    client: AsyncClient, viewer_auth_header: dict
):
    body = {"settings": {"popup_media_loading": "always"}}
    assert (await client.put("/settings/", json=body)).status_code == 401
    assert (
        await client.put("/settings/", json=body, headers=viewer_auth_header)
    ).status_code == 403


def test_validator_accepts_only_the_three_modes():
    for mode in ("auto", "ask", "always"):
        assert validate_popup_media_loading(mode) == mode
    with pytest.raises(ValueError):
        validate_popup_media_loading("off")


@pytest.mark.anyio
async def test_unknown_stored_value_is_reported_as_ask(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    from app.core import persistent_config

    async def _stored(_db):
        return "sometimes"

    monkeypatch.setattr(persistent_config.POPUP_MEDIA_LOADING, "get", _stored)
    resp = await client.get("/settings/feature-flags/")
    assert resp.json()["popup_media_loading"] == "ask"
