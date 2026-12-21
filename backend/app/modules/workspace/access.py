"""Who may reach the workspace routes."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import get_db
from app.core.identity import Identity
from app.core.permissions import TRANSFER_WORKSPACE
from app.core.tenancy import is_multi_tenant
from app.modules.auth.dependencies import require_permission
from app.modules.auth.models import ApiKey
from app.modules.auth.permissions import get_effective_permissions, get_user_roles
from app.modules.auth.service import get_user_identity
from app.platform.extensions import get_permission_extension
from app.platform.request_credential import (
    api_key_credential,
    api_key_scope_refusal,
    header_api_key_evaluated,
)


def single_tenant_only() -> None:
    """404 in ``multi_tenant`` mode, where a workspace isn't one organization's."""
    if is_multi_tenant():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")


async def workspace_administrator(
    request: Request,
    current_user: Annotated[Identity, Depends(require_permission(TRANSFER_WORKSPACE))],
    db: AsyncSession = Depends(get_db),
) -> Identity:
    """The caller, who holds ``transfer_workspace`` and sent no lesser API key.

    A ``read_only`` key may call any GET the scope rules don't name, so without
    this an administrator's read-only key could download a whole workspace. A
    key in the address or a Basic login ends up in logs and is replayed by
    browsers, so only one in ``X-Api-Key`` counts.
    """
    key = api_key_credential(db)
    if key is not None and not (
        key.scope == "full" and header_api_key_evaluated(request.scope)
    ):
        raise api_key_scope_refusal(
            "Workspace transfers need an API key with the full scope, sent in "
            "the X-Api-Key header"
        )
    return current_user


async def transfer_roles(
    session: AsyncSession, user_id: uuid.UUID | None, api_key_id: uuid.UUID | None
) -> frozenset[str] | None:
    """The role names of an account that may transfer now, or None.

    Reads past every cache: the account exists, is active and approved, and
    holds ``transfer_workspace`` through the permission extension. With
    ``api_key_id``, that key must exist, be active and unexpired, have the
    full scope, belong to the account and carry its current ``key_epoch``. A
    key id that names no row is a key that is gone, not a signed-in session.
    """
    if user_id is None:
        return None
    user = await get_user_identity(session, user_id)
    if user is None:
        return None
    # The session may hold the account from before a change.
    await session.refresh(user)
    if not user.is_active or getattr(user, "status", None) != "active":
        return None
    if api_key_id is not None:
        live_key = await session.scalar(
            select(ApiKey.id).where(
                ApiKey.id == api_key_id,
                ApiKey.user_id == user.id,
                ApiKey.is_active.is_(True),
                ApiKey.scope == "full",
                # Fails closed for an identity without one.
                ApiKey.key_epoch == getattr(user, "key_epoch", None),
                or_(
                    ApiKey.expires_at.is_(None),
                    ApiKey.expires_at > func.statement_timestamp(),
                ),
            )
        )
        if live_key is None:
            return None
    roles = await get_user_roles(session, user)
    matrix = await get_effective_permissions(session, uncached=True)
    allowed = await get_permission_extension().check_permission(
        session,
        user,
        TRANSFER_WORKSPACE,
        user_roles=roles,
        permission_matrix=matrix,
    )
    return frozenset(roles) if allowed else None
