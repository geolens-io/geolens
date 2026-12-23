"""Granular permissions: capability constants, default role matrix, and effective permissions.

Each role has a set of boolean capabilities. ``DEFAULT_ROLE_PERMISSIONS`` is
the default matrix; admins can customize it via PersistentConfig.
"""

from __future__ import annotations

import copy
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import ColumnElement, Select, and_, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db.read_snapshot import admit_next_snapshot
from app.core.identity import Identity
from app.modules.auth.models import ApiKey, Role, User, UserRole
from app.platform.extensions import get_permission_extension
from app.platform.request_credential import (
    api_key_credential,
    withholds_admin_reads,
)
from app.core.permissions import (
    ALL_CAPABILITIES,
    CREATE_LAYERS,
    DEFAULT_ROLE_PERMISSIONS,
    EDIT_METADATA,
    EXPORT,
    MANAGE_COLLECTIONS,
    MANAGE_SETTINGS,
    MANAGE_TENANTS,
    MANAGE_USERS,
    TRANSFER_WORKSPACE,
    UPLOAD,
    USE_AI_CHAT,
)

__all__ = [
    "ALL_CAPABILITIES",
    "CREATE_LAYERS",
    "DEFAULT_ROLE_PERMISSIONS",
    "EDIT_METADATA",
    "EXPORT",
    "MANAGE_COLLECTIONS",
    "MANAGE_SETTINGS",
    "MANAGE_TENANTS",
    "MANAGE_USERS",
    "TRANSFER_WORKSPACE",
    "UPLOAD",
    "USE_AI_CHAT",
    "get_effective_permissions",
    "get_user_effective_permissions",
    "get_user_roles",
    "user_has_capability",
    "validate_permission_matrix",
]


def validate_permission_matrix(matrix: Any) -> None:
    """Validate a permission matrix dict.

    Raises ValueError if:
    - matrix is not a dict
    - admin role is missing manage_users or manage_settings (lockout prevention)
    - any stored role has manage_tenants (fleet-control escalation prevention)
    - a non-admin role has manage_users, manage_settings or transfer_workspace
      (escalation prevention)

    ``manage_tenants`` is intentionally unavailable to every database-stored
    role, including admin — fleet operators get it via the deployment's
    out-of-band identity extension; allowing it here would let a per-tenant
    admin promote themselves into the fleet control plane.
    """
    if not isinstance(matrix, dict):
        raise ValueError("Permission matrix must be a dict")

    admin = matrix.get("admin")
    if admin is None:
        raise ValueError("Permission matrix must include 'admin' role")
    if not isinstance(admin, dict):
        raise ValueError("Permission matrix role 'admin' must be an object")

    for role_name, caps in matrix.items():
        if not isinstance(caps, dict):
            raise ValueError(f"Permission matrix role '{role_name}' must be an object")

    if not admin.get(MANAGE_USERS, False):
        raise ValueError(
            "Cannot remove manage_users from admin role (lockout prevention)"
        )
    if not admin.get(MANAGE_SETTINGS, False):
        raise ValueError(
            "Cannot remove manage_settings from admin role (lockout prevention)"
        )
    # Fleet control-plane authority is never assignable through PersistentConfig.
    # Check every role (including admin and custom roles) before the admin-only
    # capability checks below.
    for role_name, caps in matrix.items():
        if caps.get(MANAGE_TENANTS, False):
            raise ValueError(
                f"Cannot grant manage_tenants to stored role '{role_name}' "
                "(fleet-superadmin capability is granted out-of-band)"
            )

    # Prevent granting admin-only capabilities to non-admin roles
    for role_name, caps in matrix.items():
        if role_name == "admin":
            continue
        if caps.get(MANAGE_USERS, False):
            raise ValueError(
                f"Cannot grant manage_users to non-admin role '{role_name}'"
            )
        if caps.get(MANAGE_SETTINGS, False):
            raise ValueError(
                f"Cannot grant manage_settings to non-admin role '{role_name}'"
            )
        if caps.get(TRANSFER_WORKSPACE, False):
            raise ValueError(
                f"Cannot grant transfer_workspace to non-admin role '{role_name}'"
            )


async def get_user_roles(db: AsyncSession, user: Identity) -> set[str]:
    """Get the set of role names for a user.

    Lives here rather than in ``catalog.authorization`` because the query
    reads the auth-owned ``Role``/``UserRole`` tables and touches nothing
    catalog; ``catalog.authorization`` wraps it for its callers.
    """
    result = await db.execute(_role_names(user.id))
    return {row[0] for row in result.all()}


def _role_names(user_id: Any) -> Select[tuple[str]]:
    return (
        select(Role.name)
        .join(UserRole, Role.id == UserRole.role_id)
        .where(UserRole.user_id == user_id)
    )


def account_key_share(user_id: Any, *, wait: bool = True) -> Select:
    """``user_id``'s account row under the lock a row that references the
    account takes: a change to the account waits for the holder. Without
    ``wait`` the statement fails at once when the row is not free."""
    return (
        select(User.id)
        .where(User.id == user_id)
        .with_for_update(read=True, key_share=True, nowait=not wait)
    )


def user_standing_columns(user_id: Any) -> tuple[ColumnElement, ...]:
    """``user_id``'s role names (``roles``, an array), whether the account is
    active (``active``, NULL for no account), and its ``username``, ``email``
    and ``created_at``, as columns for another statement to select."""

    def column(attribute: Any, label: str) -> ColumnElement:
        return (
            select(attribute).where(User.id == user_id).scalar_subquery().label(label)
        )

    return (
        func.array(_role_names(user_id).scalar_subquery()).label("roles"),
        column(User.is_active, "active"),
        column(User.username, "username"),
        column(User.email, "email"),
        column(User.created_at, "created_at"),
    )


def request_roles(db: AsyncSession, roles: set[str]) -> set[str]:
    """``roles`` as they judge the request ``db`` serves: one that a publish
    or map_author key authenticates is judged without the owner's admin role,
    so the key reads the catalog as its owner would without admin rights."""
    if withholds_admin_reads(db):
        roles.discard("admin")
    return roles


async def refresh_caller(db: AsyncSession, user: Identity | None) -> set[str]:
    """Re-read the caller's roles and standing on ``db`` and return the roles.

    For a request session whose transaction ended mid-request: this runs as
    the first statement of the next snapshot, so nothing read earlier judges
    data read after it. A caller whose account, session or API key stopped
    being valid in between gets 401.
    """
    admit_next_snapshot(db)
    if user is None:
        return set()
    return request_roles(db, await caller_roles_now(db, user))


def _credential_live(
    db: AsyncSession, session_token: tuple[Any, Any] | None
) -> ColumnElement[bool]:
    """Whether a ``User`` row still stands as ``db``'s request was admitted:
    the account active, and the API key ``db`` records live or, with no key,
    the session unchanged from ``session_token``, the ``(token_version,
    sessions_revoked_at)`` it was admitted with. None leaves the session
    unjudged."""
    live: list[ColumnElement[bool]] = [
        User.is_active.is_(True),
        User.status == "active",
    ]
    key = api_key_credential(db)
    if key is not None:
        # A session token ends with a token_version bump or a revocation
        # horizon; an API key outlives both.
        live.append(
            exists().where(
                ApiKey.id == key.id,
                ApiKey.user_id == User.id,
                ApiKey.scope == key.scope,
                ApiKey.is_active.is_(True),
                ApiKey.key_epoch == User.key_epoch,
                # Not now(): that is when the transaction began, and a key
                # can run out while the transaction waits for a row.
                or_(
                    ApiKey.expires_at.is_(None),
                    ApiKey.expires_at > func.statement_timestamp(),
                ),
            )
        )
    elif session_token is not None:
        token_version, sessions_revoked_at = session_token
        live += [
            User.token_version.is_not_distinct_from(token_version),
            User.sessions_revoked_at.is_not_distinct_from(sessions_revoked_at),
        ]
    return and_(*live)


def caller_live(
    db: AsyncSession, user_id: Any, session_token: tuple[Any, Any] | None
) -> ColumnElement:
    """Whether ``user_id``'s account and the session or API key of ``db``'s
    request still stand (``live``, NULL for no account), as a column for
    another statement to select. ``session_token`` as in ``caller_roles_now``."""
    return (
        select(_credential_live(db, session_token))
        .where(User.id == user_id)
        .scalar_subquery()
        .label("live")
    )


async def caller_roles_now(
    db: AsyncSession,
    user: Identity,
    *,
    session_token: tuple[Any, Any] | None = None,
) -> set[str]:
    """Every role ``user`` holds as committed now, admin included whatever
    credential the request carries, or 401 once the account, the session or
    the API key ``db`` records stopped being valid.

    ``session_token`` is the ``(token_version, sessions_revoked_at)`` a stored
    account was admitted with, for a caller whose instance may have expired
    since or that is a snapshot of one; without it they are read off a
    stored ``user``, and any other caller's session is not judged here.
    """
    stored = isinstance(user, User)
    if session_token is None and stored and api_key_credential(db) is None:
        session_token = (user.token_version, user.sessions_revoked_at)
    statement = select(
        func.array(_role_names(user.id).scalar_subquery()).label("roles"),
        _credential_live(db, session_token).label("live"),
    ).where(User.id == user.id)
    row = (await db.execute(statement)).one_or_none()
    if row is None:
        if stored or session_token is not None:
            raise caller_revoked()
        return await get_user_roles(db, user)
    if not row.live:
        raise caller_revoked()
    return set(row.roles)


def caller_revoked() -> HTTPException:
    """The 401 a request gets once its account, session or API key ended."""
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )


_ADMITTED_CAPABILITIES = "admitted_capabilities"


def admit_capabilities(
    db: AsyncSession, user_id: Any, capabilities: Any, matrix: dict
) -> None:
    """Record that ``require_permission`` admitted ``user_id`` under
    ``capabilities``, read against ``matrix``, for this session."""
    admitted = db.info.setdefault(_ADMITTED_CAPABILITIES, {})
    held, _ = admitted.get(user_id, (frozenset(), matrix))
    admitted[user_id] = (held | frozenset(capabilities), matrix)


def admitted_capabilities(
    db: AsyncSession, user_id: Any
) -> tuple[frozenset[str], dict]:
    """The capabilities and matrix :func:`admit_capabilities` recorded for
    ``user_id`` in this session; none when nothing was recorded."""
    return db.info.get(_ADMITTED_CAPABILITIES, {}).get(user_id, (frozenset(), {}))


async def user_has_capability(db: AsyncSession, user: Any, capability: str) -> bool:
    """Return True if *user* holds *capability* via any of their assigned roles.

    Used for break-glass exemptions (e.g. the manage_settings bypass of the
    email-domain gate). *user* may be any object with a ``.id`` UUID
    attribute (User ORM or Identity).
    """
    roles = await get_user_roles(db, user)
    matrix = await get_effective_permissions(db)
    return any(matrix.get(role, {}).get(capability, False) for role in roles)


async def get_effective_permissions(
    db: AsyncSession, *, uncached: bool = False
) -> dict[str, dict[str, bool]]:
    """Return the effective permission matrix, merging DB overrides with defaults.

    New capabilities added in code updates will get their default values even if
    a custom matrix was saved before the capability existed. ``uncached`` reads
    the stored matrix as committed now, for a caller judging a write after a
    lock wait: the cache can hold the value from before a change committed.
    """
    from app.core.persistent_config import ROLE_PERMISSIONS

    stored: dict = await (
        ROLE_PERMISSIONS.get_uncached(db) if uncached else ROLE_PERMISSIONS.get(db)
    )

    result: dict[str, dict[str, bool]] = copy.deepcopy(DEFAULT_ROLE_PERMISSIONS)
    for role, caps in stored.items():
        if role not in result:
            # A custom role starts with every capability off.
            result[role] = {cap: False for cap in ALL_CAPABILITIES}
        if isinstance(caps, dict):
            result[role].update(caps)

    # Defense in depth for rows that predate validation or came from a manual
    # DB write: the tenant-editable matrix is never an authority for fleet
    # control. Permission extensions may still grant manage_tenants
    # out-of-band after this baseline matrix is resolved. A release without
    # transfer_workspace stored it unchecked for any role, so a grant to
    # anyone but an administrator is dropped here too.
    for role, caps in result.items():
        caps[MANAGE_TENANTS] = False
        if role != "admin" and caps.get(TRANSFER_WORKSPACE):
            caps[TRANSFER_WORKSPACE] = False

    return result


async def get_user_effective_permissions(
    db: AsyncSession, user: Identity
) -> dict[str, bool]:
    """Overlays can deny a matrix grant or add one, so callers must not read the
    matrix directly. The checks stay sequential: AsyncSession is not safe for
    concurrent use by overlay implementations that consult the database.
    """
    user_roles = await get_user_roles(db, user)
    matrix = await get_effective_permissions(db)
    permission_ext = get_permission_extension()
    return {
        cap: await permission_ext.check_permission(
            db,
            user,
            cap,
            user_roles=user_roles,
            permission_matrix=matrix,
        )
        for cap in ALL_CAPABILITIES
    }
