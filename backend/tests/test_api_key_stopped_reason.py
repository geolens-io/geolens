"""The API key lists say when a key stopped authenticating, and why."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import update

from app.modules.auth.models import ApiKey, User
from tests.factories import create_dataset

NOW = datetime(2026, 12, 25, 12, tzinfo=UTC)


@pytest.mark.parametrize(
    ("key", "owner", "reason"),
    [
        ({}, {}, None),
        ({"expires_at": NOW + timedelta(seconds=1)}, {}, None),
        ({"is_active": False}, {}, "revoked"),
        ({"is_active": False, "expires_at": NOW}, {"key_epoch": 2}, "revoked"),
        ({"expires_at": NOW}, {}, "expired"),
        ({}, {"key_epoch": 2}, "account_changed"),
        ({}, {"key_epoch": 2, "is_active": False}, "account_changed"),
        ({}, {"is_active": False}, "account_inactive"),
        ({}, {"status": "pending"}, "account_inactive"),
    ],
)
def test_stopped_reason(key: dict, owner: dict, reason: str | None) -> None:
    user = User(**{"key_epoch": 1, "is_active": True, "status": "active"} | owner)
    row = ApiKey(**{"key_epoch": 1, "is_active": True, "user": user} | key)
    assert row.stopped_reason(NOW) == reason


async def _login(client: AsyncClient, username: str, password: str) -> dict:
    resp = await client.post(
        "/auth/login", data={"username": username, "password": password}
    )
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


@pytest.mark.parametrize(
    ("path", "change"),
    [
        ("/admin/users/{id}", {"role": "viewer"}),
        ("/admin/users/{id}/reset-password/", {"password": None}),
    ],
    ids=["role change", "password reset"],
)
async def test_every_key_list_names_a_key_the_account_change_stopped(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session,
    path: str,
    change: dict,
) -> None:
    username = f"stopped_{uuid.uuid4().hex[:8]}"
    password = f"Aa1-not-a-real-{uuid.uuid4().hex[:8]}"
    created = await client.post(
        "/admin/users/",
        json={"username": username, "password": password, "role": "editor"},
        headers=admin_auth_header,
    )
    assert created.status_code == 201, created.text
    user_id = created.json()["id"]
    session = await _login(client, username, password)
    dataset = await create_dataset(test_db_session, created_by=uuid.UUID(user_id))
    await test_db_session.commit()

    minted = await client.post(
        "/auth/api-keys/", json={"name": "script"}, headers=session
    )
    assert minted.status_code == 201, minted.text
    key_header = {"X-Api-Key": minted.json()["key"]}
    dataset_key = await client.post(
        f"/datasets/{dataset.id}/api-keys",
        json={
            "name": "webhook",
            "expires_at": (datetime.now(UTC) + timedelta(days=30)).isoformat(),
        },
        headers=session,
    )
    assert dataset_key.status_code == 201, dataset_key.text

    async def reasons(session: dict) -> list[set[str | None]]:
        lists = [
            await client.get("/auth/api-keys/", headers=session),
            await client.get(
                f"/admin/api-keys/?user_id={user_id}", headers=admin_auth_header
            ),
            await client.get(
                f"/datasets/{dataset.id}/api-keys", headers=admin_auth_header
            ),
        ]
        for resp in lists:
            assert resp.status_code == 200, resp.text
            assert resp.json()["items"]
        return [{item["stopped_reason"] for item in r.json()["items"]} for r in lists]

    assert await reasons(session) == [{None}] * 3
    assert (await client.get("/auth/me/", headers=key_header)).status_code == 200

    if "password" in change:
        password = f"Aa1-not-a-real-{uuid.uuid4().hex[:8]}"
        change = {"password": password}
    send = client.post if "password" in change else client.patch
    changed = await send(
        path.format(id=user_id), json=change, headers=admin_auth_header
    )
    assert changed.status_code == 200, changed.text

    assert (await client.get("/auth/me/", headers=key_header)).status_code == 401
    session = await _login(client, username, password)
    assert await reasons(session) == [{"account_changed"}] * 3


async def test_a_dataset_owner_is_not_told_why_someone_elses_key_stopped(
    client: AsyncClient,
    admin_auth_header: dict,
    editor_auth_header: dict,
    test_db_session,
) -> None:
    owner = (await client.get("/auth/me/", headers=editor_auth_header)).json()["id"]
    dataset = await create_dataset(test_db_session, created_by=uuid.UUID(owner))
    await test_db_session.commit()
    path = f"/datasets/{dataset.id}/api-keys"
    expires_at = (datetime.now(UTC) + timedelta(days=30)).isoformat()
    ids = {}
    for name, headers in (("own", editor_auth_header), ("admin", admin_auth_header)):
        minted = await client.post(
            path, json={"name": name, "expires_at": expires_at}, headers=headers
        )
        assert minted.status_code == 201, minted.text
        ids[name] = uuid.UUID(minted.json()["id"])

    async def reasons(headers: dict) -> dict[str, str | None]:
        listed = await client.get(path, headers=headers)
        assert listed.status_code == 200, listed.text
        return {k["name"]: k["stopped_reason"] for k in listed.json()["items"]}

    assert await reasons(editor_auth_header) == {"own": None, "admin": None}

    await test_db_session.execute(
        update(ApiKey)
        .where(ApiKey.id.in_(ids.values()))
        .values(key_epoch=ApiKey.key_epoch + 1)
    )
    await test_db_session.commit()

    assert await reasons(editor_auth_header) == {
        "own": "account_changed",
        "admin": "withheld",
    }
    assert await reasons(admin_auth_header) == {
        "own": "account_changed",
        "admin": "account_changed",
    }
