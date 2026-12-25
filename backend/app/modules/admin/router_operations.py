"""Admin API key, infrastructure, and sharing routes."""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings as app_settings
from app.core.dependencies import get_client_ip, get_db
from app.core.identity import Identity
from app.core.persistent_config import TILE_CACHE_TTL
from app.modules.admin.schemas import (
    AdminApiKeyCreateRequest,
    AdminApiKeyListItem,
    AdminApiKeyListResponse,
    AdminShareTokenListResponse,
    AdminShareTokenResponse,
    InfrastructureConfig,
    InfrastructureResponse,
    ShareTokenSortField,
    SortDirection,
)
from app.modules.admin.service import AdminService
from app.modules.audit.service import AuditEvent, audit_emit
from app.modules.auth.dependencies import (
    require_mode_permission,
    require_permission,
    require_session_credential,
)
from app.modules.auth.models import ApiKey, User
from app.platform.ratelimit import limiter
from app.modules.auth.schemas import ApiKeyCreateResponse
from app.standards.ogc.errors import CONFLICT_RESPONSE

router = APIRouter()


def _api_key_response(key: ApiKey) -> AdminApiKeyListItem:
    return AdminApiKeyListItem(
        id=key.id,
        user_id=key.user_id,
        name=key.name,
        fingerprint=key.fingerprint,
        is_active=key.is_active,
        expires_at=key.expires_at,
        scope=key.scope,
        dataset_id=key.dataset_id,
        created_at=key.created_at,
        last_used_at=key.last_used_at,
        stopped_reason=key.stopped_reason(datetime.now(timezone.utc)),
    )


@router.post(
    "/api-keys",
    response_model=ApiKeyCreateResponse,
    status_code=status.HTTP_201_CREATED,
    include_in_schema=False,
    summary="Create an API key for a user",
)
@router.post(
    "/api-keys/",
    response_model=ApiKeyCreateResponse,
    status_code=status.HTTP_201_CREATED,
    # A pending/suspended/deactivated target user raises 409.
    responses={409: CONFLICT_RESPONSE},
    summary="Create an API key for a user",
)
@limiter.limit("30/minute")
async def create_api_key(
    body: AdminApiKeyCreateRequest,
    request: Request,
    current_user: User = Depends(require_permission("manage_users")),
    _session: Identity = Depends(require_session_credential),
    db: AsyncSession = Depends(get_db),
) -> ApiKeyCreateResponse:
    """Create an API key for a user (admin only).

    The raw key is returned only in this response and cannot be retrieved again.
    Requires a signed-in session: a request that presents an API key gets 403.
    """
    from app.modules.auth.service import (
        ApiKeyTargetUserInactiveError,
        ApiKeyTargetUserNotFoundError,
        create_api_key_for_user,
        lock_current_session_owner,
    )

    await lock_current_session_owner(db, current_user)
    try:
        api_key, raw_key = await create_api_key_for_user(
            db,
            body.user_id,
            body.name,
            expires_at=body.expires_at,
            scope=body.scope,
        )
    except ApiKeyTargetUserNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found",
        ) from exc
    except ApiKeyTargetUserInactiveError as exc:
        # Pending/suspended/deactivated owners cannot receive keys:
        # a pre-approval key must not wake up privileged.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="API keys can only be created for active users",
        ) from exc
    await audit_emit(
        db,
        AuditEvent(
            user_id=current_user.id,
            action="api_key.create",
            resource_type="api_key",
            resource_id=api_key.id,
            details={
                "name": body.name,
                "fingerprint": api_key.fingerprint,
                "target_user_id": str(body.user_id),
                "expires_at": (
                    api_key.expires_at.isoformat() if api_key.expires_at else None
                ),
                "scope": api_key.scope,
            },
            ip_address=get_client_ip(request),
        ),
    )
    await db.commit()
    assert api_key.fingerprint is not None
    return ApiKeyCreateResponse(
        id=api_key.id,
        key=raw_key,
        fingerprint=api_key.fingerprint,
        name=api_key.name,
        expires_at=api_key.expires_at,
        scope=api_key.scope,
        created_at=api_key.created_at,
    )


@router.get(
    "/api-keys",
    response_model=AdminApiKeyListResponse,
    dependencies=[Depends(require_permission("manage_users"))],
    include_in_schema=False,
    summary="List all API keys",
)
@router.get(
    "/api-keys/",
    response_model=AdminApiKeyListResponse,
    dependencies=[Depends(require_permission("manage_users"))],
    summary="List all API keys",
)
async def list_api_keys(
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    user_id: uuid.UUID | None = Query(None, description="Filter by user ID"),
    db: AsyncSession = Depends(get_db),
) -> AdminApiKeyListResponse:
    """List all API keys (admin only). Never returns the raw key."""
    stmt = select(ApiKey).join(User, ApiKey.user_id == User.id)
    if user_id is not None:
        stmt = stmt.where(ApiKey.user_id == user_id)
    total = (
        await db.execute(select(func.count()).select_from(stmt.subquery()))
    ).scalar_one()
    # Breaking timestamp ties keeps pages stable across refetches.
    stmt = stmt.order_by(ApiKey.created_at.desc(), ApiKey.id.desc())
    keys = (await db.execute(stmt.offset(skip).limit(limit))).scalars().all()
    return AdminApiKeyListResponse(
        items=[_api_key_response(key) for key in keys], total=total
    )


@router.delete(
    "/api-keys/{key_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Revoke any API key",
)
@limiter.limit("30/minute")
async def revoke_api_key(
    key_id: uuid.UUID,
    request: Request,
    current_user: User = Depends(require_permission("manage_users")),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Revoke (soft-delete) an API key (admin only)."""
    api_key = (
        await db.execute(
            select(ApiKey)
            .join(User, ApiKey.user_id == User.id)
            .where(ApiKey.id == key_id)
        )
    ).scalar_one_or_none()
    if api_key is None:
        raise HTTPException(status_code=404, detail="API key not found")
    api_key.is_active = False
    await audit_emit(
        db,
        AuditEvent(
            user_id=current_user.id,
            action="api_key.revoke",
            resource_type="api_key",
            resource_id=key_id,
            details={
                "name": api_key.name,
                "fingerprint": api_key.fingerprint,
                "target_user_id": str(api_key.user_id),
            },
            ip_address=get_client_ip(request),
        ),
    )
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/infrastructure",
    response_model=InfrastructureResponse,
    include_in_schema=False,
    summary="Get infrastructure status",
)
@router.get(
    "/infrastructure/",
    response_model=InfrastructureResponse,
    summary="Get infrastructure status",
)
async def get_infrastructure(
    _user: User = Depends(
        require_mode_permission(
            single_tenant="manage_users", multi_tenant="manage_tenants"
        )
    ),
    db: AsyncSession = Depends(get_db),
) -> InfrastructureResponse:
    """Return infrastructure configuration, live health status, and OIDC provider connectivity."""
    from app.observability.health.service import (
        check_health,
        check_oidc_health,
        check_worker_health,
    )

    config = InfrastructureConfig(
        storage_provider=app_settings.storage_provider,
        cache_provider="redis" if app_settings.redis_url else "memory",
        database_type=(
            "external" if app_settings.database_url_override else "docker-compose"
        ),
        database_pooler=(
            "external" if app_settings.db_use_external_pooler else "internal"
        ),
        tile_cache="cdn",
        tile_cache_ttl=await TILE_CACHE_TTL.get(db),
        cdn_configured=bool(app_settings.cdn_base_url),
    )
    health, oidc_health, worker = await asyncio.gather(
        check_health(include_errors=True), check_oidc_health(db), check_worker_health()
    )
    return InfrastructureResponse(
        config=config,
        health={**health["providers"], "worker": worker},
        oidc_providers=oidc_health,
    )


@router.get(
    "/share-tokens",
    response_model=AdminShareTokenListResponse,
    dependencies=[Depends(require_permission("manage_users"))],
    include_in_schema=False,
    summary="List share tokens",
)
@router.get(
    "/share-tokens/",
    response_model=AdminShareTokenListResponse,
    dependencies=[Depends(require_permission("manage_users"))],
    summary="List share tokens",
)
async def list_share_tokens_endpoint(
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    search: str | None = Query(None, max_length=200),
    status_filter: str | None = Query(
        None, alias="status", pattern="^(active|expired|revoked)$"
    ),
    sort: ShareTokenSortField = Query(
        "created_at",
        description=(
            "Column to order by. Link status is not sortable: it is derived "
            "from is_active and expires_at after the query returns."
        ),
    ),
    order: SortDirection = Query("desc", description="Sort direction."),
    db: AsyncSession = Depends(get_db),
) -> AdminShareTokenListResponse:
    """List basic share-token inventory with map info; no quotas or domain controls (admin only).

    `sort` and `order` are closed enums, so an unrecognised value is refused
    with a 422 and never reaches the query.
    """
    from app.modules.catalog.maps.service import list_share_tokens

    tokens, total = await list_share_tokens(
        db,
        skip,
        limit,
        search=search,
        status_filter=status_filter,
        sort=sort,
        order=order,
    )
    return AdminShareTokenListResponse(
        tokens=[AdminShareTokenResponse(**token) for token in tokens], total=total
    )


@router.delete(
    "/share-tokens/{token_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Revoke a share token",
)
@limiter.limit("30/minute")
async def admin_revoke_share_token(
    token_id: uuid.UUID,
    request: Request,
    current_user: User = Depends(require_permission("manage_users")),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Revoke a basic share token and cascade to its embed tokens; no quota controls (admin only)."""
    admin = AdminService(db)
    result = await admin.revoke_share_token_with_cascade(token_id, current_user)
    if result is None:
        raise HTTPException(status_code=404, detail="Share token not found")
    revoked_token_id, map_id, cascade_count = result
    await audit_emit(
        db,
        AuditEvent(
            user_id=current_user.id,
            action="map.admin_share_revoke",
            resource_type="map_share_token",
            resource_id=revoked_token_id,
            details={
                "map_id": str(map_id),
                "cascade_embed_count": cascade_count,
            },
            ip_address=get_client_ip(request),
        ),
    )
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
