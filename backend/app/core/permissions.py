"""Core permission constants and default role matrix."""

from __future__ import annotations

# Off until a package can be exported and imported end to end. While it is off
# the routes aren't mounted and no worker takes transfer jobs, so the
# capability does nothing. A saved or imported matrix may already grant it to
# ``admin``, the only role the matrix accepts it for, and a permission
# extension may grant it to anyone.
WORKSPACE_TRANSFER_ENABLED: bool = False

UPLOAD = "upload"
CREATE_LAYERS = "create_layers"
EXPORT = "export"
EDIT_METADATA = "edit_metadata"
MANAGE_COLLECTIONS = "manage_collections"
USE_AI_CHAT = "use_ai_chat"
MANAGE_USERS = "manage_users"
MANAGE_SETTINGS = "manage_settings"
# Fleet-superadmin capability. Never grant to the
# default "admin" role — a per-tenant admin must not gain cross-tenant
# tenant CRUD (IDOR). Granted out-of-band by ops.
MANAGE_TENANTS = "manage_tenants"
TRANSFER_WORKSPACE = "transfer_workspace"

ALL_CAPABILITIES: list[str] = [
    UPLOAD,
    CREATE_LAYERS,
    EXPORT,
    EDIT_METADATA,
    MANAGE_COLLECTIONS,
    USE_AI_CHAT,
    MANAGE_USERS,
    MANAGE_SETTINGS,
    MANAGE_TENANTS,
]

DEFAULT_ROLE_PERMISSIONS: dict[str, dict[str, bool]] = {
    "viewer": {
        UPLOAD: False,
        CREATE_LAYERS: False,
        EXPORT: True,
        EDIT_METADATA: False,
        MANAGE_COLLECTIONS: False,
        USE_AI_CHAT: False,
        MANAGE_USERS: False,
        MANAGE_SETTINGS: False,
        MANAGE_TENANTS: False,
    },
    "editor": {
        UPLOAD: True,
        CREATE_LAYERS: True,
        EXPORT: True,
        EDIT_METADATA: True,
        MANAGE_COLLECTIONS: True,
        USE_AI_CHAT: True,
        MANAGE_USERS: False,
        MANAGE_SETTINGS: False,
        MANAGE_TENANTS: False,
    },
    "admin": {
        UPLOAD: True,
        CREATE_LAYERS: True,
        EXPORT: True,
        EDIT_METADATA: True,
        MANAGE_COLLECTIONS: True,
        USE_AI_CHAT: True,
        MANAGE_USERS: True,
        MANAGE_SETTINGS: True,
        # Fleet-superadmin only, never a per-tenant admin (IDOR risk).
        MANAGE_TENANTS: False,
    },
}
