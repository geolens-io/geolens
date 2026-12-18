"""Nothing reaches workspace export and import until the feature is finished.

No test here looks at ``WORKSPACE_TRANSFER_ENABLED``, so turning the feature on
means changing this file.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient

from app.core.permissions import (
    ALL_CAPABILITIES,
    DEFAULT_ROLE_PERMISSIONS,
    TRANSFER_WORKSPACE,
    WORKSPACE_TRANSFER_ENABLED,
)


def test_the_constant_is_off():
    assert WORKSPACE_TRANSFER_ENABLED is False


def test_no_workspace_route_is_in_the_openapi_document():
    from app.api.main import app

    paths = app.openapi()["paths"]
    assert "/admin/users/" in paths
    assert [path for path in paths if "/admin/workspace" in path] == []


def test_the_capability_is_in_no_list_and_no_default_role():
    assert TRANSFER_WORKSPACE not in ALL_CAPABILITIES
    assert {
        role
        for role, caps in DEFAULT_ROLE_PERMISSIONS.items()
        if TRANSFER_WORKSPACE in caps
    } == set()


@pytest.mark.anyio
async def test_an_administrators_permissions_do_not_name_it(
    client: AsyncClient, admin_auth_header: dict
):
    response = await client.get("/auth/me/permissions/", headers=admin_auth_header)

    assert response.status_code == 200
    assert "manage_users" in response.text
    assert TRANSFER_WORKSPACE not in response.text
