"""Who may reach the workspace routes."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import get_db
from app.core.identity import Identity
from app.core.permissions import TRANSFER_WORKSPACE
from app.core.tenancy import is_multi_tenant
from app.modules.auth.dependencies import require_permission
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
