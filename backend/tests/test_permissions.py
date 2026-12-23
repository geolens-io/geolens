"""Tests for the granular permissions system."""

import pytest


# ---------------------------------------------------------------------------
# Permissions module, PersistentConfig key, defaults
# ---------------------------------------------------------------------------


class TestDefaultPermissions:
    """Default permission matrix matches current role behavior."""

    def test_default_permissions_viewer(self):
        from app.modules.auth.permissions import DEFAULT_ROLE_PERMISSIONS

        viewer = DEFAULT_ROLE_PERMISSIONS["viewer"]
        assert viewer["export"] is True
        assert viewer["upload"] is False
        assert viewer["create_layers"] is False
        assert viewer["edit_metadata"] is False
        assert viewer["manage_collections"] is False
        assert viewer["manage_users"] is False
        assert viewer["manage_settings"] is False
        assert viewer["transfer_workspace"] is False

    def test_default_permissions_editor(self):
        from app.modules.auth.permissions import DEFAULT_ROLE_PERMISSIONS

        editor = DEFAULT_ROLE_PERMISSIONS["editor"]
        assert editor["upload"] is True
        assert editor["create_layers"] is True
        assert editor["export"] is True
        assert editor["edit_metadata"] is True
        assert editor["manage_collections"] is True
        assert editor["use_ai_chat"] is True
        assert editor["manage_users"] is False
        assert editor["manage_settings"] is False
        assert editor["transfer_workspace"] is False

    def test_default_permissions_admin(self):
        from app.modules.auth.permissions import (
            DEFAULT_ROLE_PERMISSIONS,
            MANAGE_TENANTS,
        )

        admin = DEFAULT_ROLE_PERMISSIONS["admin"]
        assert admin["transfer_workspace"] is True
        # MANAGE_TENANTS is False for per-tenant admins —
        # it is a fleet-superadmin-only capability granted out-of-band.
        # All other admin capabilities are True.
        for cap, val in admin.items():
            if cap == MANAGE_TENANTS:
                assert val is False, (
                    "CR-02: MANAGE_TENANTS must be False for default admin role "
                    "(fleet-superadmin only, not per-tenant admin)"
                )
            else:
                assert val is True, f"Admin should have {cap}=True"

    def test_all_capabilities_complete(self):
        from app.modules.auth.permissions import ALL_CAPABILITIES

        assert ALL_CAPABILITIES == [
            "upload",
            "create_layers",
            "export",
            "edit_metadata",
            "manage_collections",
            "use_ai_chat",
            "manage_users",
            "manage_settings",
            "manage_tenants",  # fleet superadmin capability
            "transfer_workspace",
        ]


class TestGetEffectivePermissions:
    """get_effective_permissions() reads from PersistentConfig, merges with defaults."""

    @pytest.mark.anyio
    async def test_get_effective_permissions_defaults(self, client, test_db_session):
        """When no DB override exists, returns DEFAULT_ROLE_PERMISSIONS."""
        from app.modules.auth.permissions import (
            DEFAULT_ROLE_PERMISSIONS,
            get_effective_permissions,
        )

        result = await get_effective_permissions(test_db_session)
        assert result == DEFAULT_ROLE_PERMISSIONS

    @pytest.mark.anyio
    async def test_get_effective_permissions_override(
        self, client, admin_auth_header, test_db_session
    ):
        """After setting custom matrix via settings API, get_effective_permissions returns merged result."""
        from app.modules.auth.permissions import get_effective_permissions

        # Override: give viewer upload=True
        custom = {
            "viewer": {
                "upload": True,
                "create_layers": False,
                "export": True,
                "edit_metadata": False,
                "manage_collections": False,
                "use_ai_chat": False,
                "manage_users": False,
                "manage_settings": False,
            },
            "editor": {
                "upload": True,
                "create_layers": True,
                "export": True,
                "edit_metadata": True,
                "manage_collections": True,
                "use_ai_chat": True,
                "manage_users": False,
                "manage_settings": False,
            },
            "admin": {
                "upload": True,
                "create_layers": True,
                "export": True,
                "edit_metadata": True,
                "manage_collections": True,
                "use_ai_chat": True,
                "manage_users": True,
                "manage_settings": True,
            },
        }
        resp = await client.put(
            "/settings/",
            json={"settings": {"role_permissions": custom}},
            headers=admin_auth_header,
        )
        assert resp.status_code == 200

        result = await get_effective_permissions(test_db_session)
        assert result["viewer"]["upload"] is True
        assert result["admin"]["transfer_workspace"] is True

        # Cleanup: reset to defaults
        resp = await client.post(
            "/settings/reset/",
            json={"keys": ["role_permissions"]},
            headers=admin_auth_header,
        )
        assert resp.status_code == 200

    @pytest.mark.anyio
    async def test_legacy_stored_manage_tenants_is_scrubbed(
        self, monkeypatch, test_db_session
    ):
        """Read-time defense blocks malicious rows saved before the validator."""
        from unittest.mock import AsyncMock

        from app.core.persistent_config import ROLE_PERMISSIONS
        from app.modules.auth.permissions import get_effective_permissions

        monkeypatch.setattr(
            ROLE_PERMISSIONS,
            "get",
            AsyncMock(
                return_value={
                    "admin": {"manage_tenants": True},
                    "legacy_fleet_role": {
                        "manage_tenants": True,
                        "upload": True,
                    },
                }
            ),
        )

        result = await get_effective_permissions(test_db_session)
        assert result["admin"]["manage_tenants"] is False
        assert result["legacy_fleet_role"]["manage_tenants"] is False
        assert result["legacy_fleet_role"]["upload"] is True

    @pytest.mark.anyio
    async def test_a_stored_workspace_transfer_grant_counts_for_admin_only(
        self, monkeypatch, test_db_session
    ):
        """A release without the capability stored it unchecked for any role."""
        from unittest.mock import AsyncMock

        from app.core.persistent_config import ROLE_PERMISSIONS
        from app.modules.auth.permissions import get_effective_permissions

        stored = {
            "admin": {"transfer_workspace": True},
            "editor": {"transfer_workspace": True, "upload": False},
            "courier": {"transfer_workspace": True, "export": True},
        }
        monkeypatch.setattr(ROLE_PERMISSIONS, "get", AsyncMock(return_value=stored))

        result = await get_effective_permissions(test_db_session)

        assert result["admin"]["transfer_workspace"] is True
        assert result["editor"]["transfer_workspace"] is False
        assert result["courier"]["transfer_workspace"] is False
        assert (result["editor"]["upload"], result["courier"]["export"]) == (
            False,
            True,
        )
        assert result["viewer"]["transfer_workspace"] is False


class TestSettingsIntegration:
    """Admin can GET/PUT role_permissions via settings API."""

    @pytest.mark.anyio
    async def test_get_put_permissions(self, client, admin_auth_header):
        """Admin can see role_permissions in settings and update them."""
        # GET all settings should include permissions tab
        resp = await client.get("/settings/all/", headers=admin_auth_header)
        assert resp.status_code == 200
        data = resp.json()
        assert "permissions" in data["tabs"]
        perm_items = data["tabs"]["permissions"]
        keys = [item["key"] for item in perm_items]
        assert "role_permissions" in keys

        # Revoke viewer data export and administrator workspace transfer.
        custom = {
            "viewer": {
                "upload": False,
                "create_layers": False,
                "export": False,
                "edit_metadata": False,
                "manage_collections": False,
                "use_ai_chat": False,
                "manage_users": False,
                "manage_settings": False,
            },
            "editor": {
                "upload": True,
                "create_layers": True,
                "export": True,
                "edit_metadata": True,
                "manage_collections": True,
                "use_ai_chat": True,
                "manage_users": False,
                "manage_settings": False,
            },
            "admin": {
                "upload": True,
                "create_layers": True,
                "export": True,
                "edit_metadata": True,
                "manage_collections": True,
                "use_ai_chat": True,
                "manage_users": True,
                "manage_settings": True,
                "transfer_workspace": False,
            },
        }
        resp = await client.put(
            "/settings/",
            json={"settings": {"role_permissions": custom}},
            headers=admin_auth_header,
        )
        assert resp.status_code == 200

        # Verify it stuck
        resp = await client.get("/settings/all/", headers=admin_auth_header)
        data = resp.json()
        perm_items = data["tabs"]["permissions"]
        rp = next(i for i in perm_items if i["key"] == "role_permissions")
        assert rp["value"]["viewer"]["export"] is False
        assert rp["source"] == "overridden"

        resp = await client.get("/auth/me/permissions/", headers=admin_auth_header)
        assert resp.status_code == 200
        assert resp.json()["permissions"]["transfer_workspace"] is False

        # Cleanup
        await client.post(
            "/settings/reset/",
            json={"keys": ["role_permissions"]},
            headers=admin_auth_header,
        )

    @pytest.mark.anyio
    async def test_admin_lockout_prevention(self, client, admin_auth_header):
        """PUT that removes admin.manage_users or admin.manage_settings is rejected."""
        # Try to remove manage_users from admin
        bad_matrix = {
            "viewer": {
                "upload": False,
                "create_layers": False,
                "export": True,
                "edit_metadata": False,
                "manage_collections": False,
                "use_ai_chat": False,
                "manage_users": False,
                "manage_settings": False,
            },
            "editor": {
                "upload": True,
                "create_layers": True,
                "export": True,
                "edit_metadata": True,
                "manage_collections": True,
                "use_ai_chat": True,
                "manage_users": False,
                "manage_settings": False,
            },
            "admin": {
                "upload": True,
                "create_layers": True,
                "export": True,
                "edit_metadata": True,
                "manage_collections": True,
                "use_ai_chat": True,
                "manage_users": False,
                "manage_settings": True,
            },
        }
        resp = await client.put(
            "/settings/",
            json={"settings": {"role_permissions": bad_matrix}},
            headers=admin_auth_header,
        )
        assert resp.status_code == 422  # validation error

        # Also try removing manage_settings
        bad_matrix["admin"]["manage_users"] = True
        bad_matrix["admin"]["manage_settings"] = False
        resp = await client.put(
            "/settings/",
            json={"settings": {"role_permissions": bad_matrix}},
            headers=admin_auth_header,
        )
        assert resp.status_code == 422

    @pytest.mark.anyio
    async def test_manage_tenants_cannot_be_stored_for_admin(
        self, client, admin_auth_header
    ):
        """Tenant-editable settings cannot grant fleet control to any role."""
        matrix = {
            "admin": {
                "manage_users": True,
                "manage_settings": True,
                "manage_tenants": True,
            }
        }
        resp = await client.put(
            "/settings/",
            json={"settings": {"role_permissions": matrix}},
            headers=admin_auth_header,
        )
        assert resp.status_code == 422
        assert "manage_tenants" in resp.json()["detail"]

    @pytest.mark.anyio
    @pytest.mark.parametrize("role", ["editor", "courier"])
    async def test_transfer_workspace_cannot_be_stored_for_another_role(
        self, client, admin_auth_header, role
    ):
        """An editor with it could download every private dataset."""
        matrix = {
            "admin": {"manage_users": True, "manage_settings": True},
            role: {"transfer_workspace": True},
        }
        resp = await client.put(
            "/settings/",
            json={"settings": {"role_permissions": matrix}},
            headers=admin_auth_header,
        )
        assert resp.status_code == 422
        # The response keeps a custom role's name out, so ask the validator
        # which rule refused.
        from app.modules.auth.permissions import validate_permission_matrix

        with pytest.raises(ValueError, match="transfer_workspace"):
            validate_permission_matrix(matrix)


def test_matrix_validator_rejects_manage_tenants_for_every_stored_role():
    """The central validator includes admin and custom roles in the fleet gate."""
    from app.modules.auth.permissions import validate_permission_matrix

    for role_name in ("admin", "viewer", "custom_operator"):
        matrix = {
            "admin": {"manage_users": True, "manage_settings": True},
            role_name: {
                "manage_users": role_name == "admin",
                "manage_settings": role_name == "admin",
                "manage_tenants": True,
            },
        }
        with pytest.raises(ValueError, match="manage_tenants"):
            validate_permission_matrix(matrix)


@pytest.mark.parametrize("granted", [True, False])
def test_matrix_validator_lets_admin_hold_or_drop_transfer_workspace(granted):
    """Turning it off locks nobody out, so it isn't refused."""
    from app.modules.auth.permissions import validate_permission_matrix

    validate_permission_matrix(
        {
            "admin": {
                "manage_users": True,
                "manage_settings": True,
                "transfer_workspace": granted,
            },
            "editor": {"transfer_workspace": False},
        }
    )


def test_matrix_validator_rejects_non_object_admin_role_cleanly():
    """Malformed direct callers receive a validation error, not AttributeError."""
    from app.modules.auth.permissions import validate_permission_matrix

    with pytest.raises(ValueError, match="admin.*object"):
        validate_permission_matrix({"admin": "not-an-object"})


@pytest.mark.anyio
async def test_settings_rejects_coerced_false_admin_capabilities(
    client, admin_auth_header
):
    """Canonical booleans, not raw JSON truthiness, drive lockout checks."""
    response = await client.put(
        "/settings/",
        json={
            "settings": {
                "role_permissions": {
                    "admin": {
                        "manage_users": "false",
                        "manage_settings": "false",
                    }
                }
            }
        },
        headers=admin_auth_header,
    )

    assert response.status_code == 422
    assert "lockout prevention" in response.json()["detail"]


# ---------------------------------------------------------------------------
# require_permission() factory and /auth/me/permissions endpoint
# ---------------------------------------------------------------------------


class TestRequirePermission:
    """require_permission() dependency factory."""

    @pytest.mark.anyio
    async def test_me_permissions_endpoint(
        self, client, admin_auth_header, editor_auth_header, viewer_auth_header
    ):
        """GET /auth/me/permissions returns effective permissions for each role."""
        # Admin should have all True EXCEPT manage_tenants (fleet-superadmin only).
        resp = await client.get("/auth/me/permissions/", headers=admin_auth_header)
        assert resp.status_code == 200
        data = resp.json()
        assert "permissions" in data
        perms = data["permissions"]
        assert len(perms) == 10
        assert perms["transfer_workspace"] is True
        for cap, val in perms.items():
            if cap == "manage_tenants":
                # fleet-superadmin only; False for per-tenant admins
                assert val is False, (
                    "CR-02: manage_tenants must be False for default admin role"
                )
            else:
                assert val is True, f"Admin should have {cap}=True"

        # Editor should have upload=True, manage_users=False
        resp = await client.get("/auth/me/permissions/", headers=editor_auth_header)
        assert resp.status_code == 200
        perms = resp.json()["permissions"]
        assert perms["upload"] is True
        assert perms["manage_users"] is False
        assert perms["manage_settings"] is False
        assert perms["transfer_workspace"] is False

        # Viewer should have export=True, upload=False
        resp = await client.get("/auth/me/permissions/", headers=viewer_auth_header)
        assert resp.status_code == 200
        perms = resp.json()["permissions"]
        assert perms["export"] is True
        assert perms["upload"] is False
        assert perms["transfer_workspace"] is False

    @pytest.mark.anyio
    async def test_me_permissions_honors_overlay_denial(
        self, client, admin_auth_header, monkeypatch
    ):
        """The UI permission snapshot cannot bypass a stricter overlay policy."""
        import app.platform.extensions as ext_mod
        from app.platform.extensions.defaults import DefaultPermissionExtension

        seen: list[str] = []

        class DenyUploadExtension(DefaultPermissionExtension):
            async def check_permission(
                self,
                db,
                user,
                capability,
                *,
                user_roles,
                permission_matrix=None,
                resource=None,
            ):
                seen.append(capability)
                if capability == "upload":
                    return False
                return await super().check_permission(
                    db,
                    user,
                    capability,
                    user_roles=user_roles,
                    permission_matrix=permission_matrix,
                    resource=resource,
                )

        monkeypatch.setitem(ext_mod._extensions, "permission", DenyUploadExtension())

        response = await client.get("/auth/me/permissions/", headers=admin_auth_header)

        assert response.status_code == 200
        assert response.json()["permissions"]["upload"] is False
        from app.modules.auth.permissions import ALL_CAPABILITIES

        assert set(seen) == set(ALL_CAPABILITIES)

    @pytest.mark.anyio
    async def test_me_permissions_honors_overlay_grant(
        self, client, admin_auth_header, monkeypatch
    ):
        """Out-of-band fleet grants are represented in the UI snapshot."""
        import app.platform.extensions as ext_mod
        from app.platform.extensions.defaults import DefaultPermissionExtension

        class GrantTenantExtension(DefaultPermissionExtension):
            async def check_permission(
                self,
                db,
                user,
                capability,
                *,
                user_roles,
                permission_matrix=None,
                resource=None,
            ):
                if capability == "manage_tenants":
                    return True
                return await super().check_permission(
                    db,
                    user,
                    capability,
                    user_roles=user_roles,
                    permission_matrix=permission_matrix,
                    resource=resource,
                )

        monkeypatch.setitem(ext_mod._extensions, "permission", GrantTenantExtension())

        response = await client.get("/auth/me/permissions/", headers=admin_auth_header)

        assert response.status_code == 200
        assert response.json()["permissions"]["manage_tenants"] is True

    @pytest.mark.anyio
    async def test_permissions_update_reflected(
        self, client, admin_auth_header, viewer_auth_header
    ):
        """After admin updates permissions, /auth/me/permissions reflects new values."""
        # Give viewer upload=True
        custom = {
            "viewer": {
                "upload": True,
                "create_layers": False,
                "export": True,
                "edit_metadata": False,
                "manage_collections": False,
                "use_ai_chat": False,
                "manage_users": False,
                "manage_settings": False,
            },
            "editor": {
                "upload": True,
                "create_layers": True,
                "export": True,
                "edit_metadata": True,
                "manage_collections": True,
                "use_ai_chat": True,
                "manage_users": False,
                "manage_settings": False,
            },
            "admin": {
                "upload": True,
                "create_layers": True,
                "export": True,
                "edit_metadata": True,
                "manage_collections": True,
                "use_ai_chat": True,
                "manage_users": True,
                "manage_settings": True,
            },
        }
        resp = await client.put(
            "/settings/",
            json={"settings": {"role_permissions": custom}},
            headers=admin_auth_header,
        )
        assert resp.status_code == 200

        # Viewer should now have upload=True
        resp = await client.get("/auth/me/permissions/", headers=viewer_auth_header)
        assert resp.status_code == 200
        perms = resp.json()["permissions"]
        assert perms["upload"] is True

        # Cleanup
        await client.post(
            "/settings/reset/",
            json={"keys": ["role_permissions"]},
            headers=admin_auth_header,
        )
