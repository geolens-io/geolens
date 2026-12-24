"""Public sharing, visibility checks, and style export routes for saved maps."""

from __future__ import annotations

import html
import uuid
from datetime import datetime, timezone
from typing import Literal

from fastapi import (
    APIRouter,
    Body,
    Depends,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    status,
)
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db.tenant_schema import tenant_data_schema
from app.core.dependencies import get_db
from app.core.identity import Identity
from app.core.public_urls import (
    get_browser_reachable_api_url,
    get_browser_reachable_app_url,
)
from app.core.tenancy import is_multi_tenant
from app.modules.audit.service import AuditEvent, audit_emit
from app.modules.catalog.write_recheck import expect_caller_row
from app.modules.auth.dependencies import (
    get_current_active_user,
    get_optional_user,
    get_optional_user_fail_open,
    reject_unresolvable_credentials,
    require_permission,
)
from app.modules.catalog.authorization import ANONYMOUS_MAP_VISIBILITIES
from app.modules.catalog.authorization import check_map_access, get_user_roles
from app.modules.catalog.link_preview import preview_description
from app.modules.catalog.maps._router_helpers import (
    _build_frame_ancestors,
    _layers_from_tuples,
)
from app.modules.catalog.maps.models import MapShareToken
from app.modules.catalog.maps.schemas import (
    ShareTokenRequest,
    ShareTokenResponse,
    ShareTokenRotatedResponse,
    SharedMapResponse,
    VisibilityCheckResponse,
)
from app.modules.catalog.maps.sharing import get_share_card_image_url
from app.modules.catalog.maps.service import (
    _validate_share_token,
    check_map_ownership,
    create_share_token,
    filter_layer_rows_by_dataset_visibility,
    terrain_dataset_ids_visible_to,
    get_active_share_token,
    get_map,
    get_map_with_layers,
    get_shared_map,
    lock_layer_datasets,
    lock_map_layers,
    map_group_layer_gaps,
    revoke_share_token_by_map,
    update_share_token,
    validate_public_visibility,
)
from app.modules.catalog.maps.style_json import build_maplibre_style
from app.modules.embed_tokens.service import (
    mint_refusals,
    revoke_embed_tokens_by_map,
    rotate_embed_token,
)
from app.platform.cache.scope import public_cache_control
from app.platform.extensions.reader_theme import current_reader_theme
from app.platform.request_credential import refuse_publish_key
from app.standards.ogc.errors import FORBIDDEN_RESPONSE, GONE_RESPONSE

router = APIRouter()


@router.get(
    "/shared/{token}/card",
    response_class=HTMLResponse,
    include_in_schema=False,
)
async def shared_map_card_endpoint(
    token: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> HTMLResponse:
    """Return crawler HTML for a public shared map.

    Invalid, expired, revoked, and non-public links return 404 before map
    details render; user-controlled text is escaped before entering
    social-card metadata.
    """
    token_obj = await _validate_share_token(db, token)
    map_obj = None
    if token_obj is not None and not isinstance(token_obj, str):
        map_obj = await get_map(db, token_obj.map_id)
    if map_obj is None or map_obj.visibility not in ANONYMOUS_MAP_VISIBILITIES:
        # "Copy Link" copies this /card URL — return 200 HTML
        # with a meta-refresh into the SPA shell (not bare 404 JSON) so it
        # lands on the same "link expired" page as /m/{token}.
        viewer_url = f"/m/{html.escape(token)}"
        fallback_html = (
            "<!doctype html>\n"
            "<html><head>\n"
            '<meta charset="UTF-8">\n'
            f'<meta http-equiv="refresh" content="0;url={viewer_url}">\n'
            "</head><body></body></html>"
        )
        return HTMLResponse(
            content=fallback_html,
            headers={"Cache-Control": "no-store"},
        )

    image_url = await get_share_card_image_url(db, request, map_obj)
    image_url = html.escape(image_url, quote=True)
    title = html.escape(map_obj.name or "GeoLens Map")
    description = html.escape(
        preview_description(map_obj.description, "View this map on GeoLens")
    )
    viewer_url = f"/m/{html.escape(token)}"
    card_html = (
        "<!doctype html>\n"
        "<html><head>\n"
        '<meta charset="UTF-8">\n'
        '<meta property="og:type" content="website">\n'
        f'<meta property="og:title" content="{title}">\n'
        f'<meta property="og:description" content="{description}">\n'
        f'<meta property="og:image" content="{image_url}">\n'
        '<meta name="twitter:card" content="summary_large_image">\n'
        f'<meta name="twitter:title" content="{title}">\n'
        f'<meta name="twitter:description" content="{description}">\n'
        f'<meta name="twitter:image" content="{image_url}">\n'
        f'<meta http-equiv="refresh" content="0;url={viewer_url}">\n'
        "</head><body></body></html>"
    )
    return HTMLResponse(
        content=card_html,
        headers={"Cache-Control": public_cache_control(300)},
    )


@router.get(
    "/shared/{token}",
    response_model=SharedMapResponse,
    responses={403: FORBIDDEN_RESPONSE, 410: GONE_RESPONSE},
    summary="Get a shared map",
)
async def get_shared_map_endpoint(
    token: str,
    response: Response,
    request: Request,
    user: Identity | None = Depends(get_optional_user_fail_open),
    embed_token: str | None = Header(
        default=None,
        alias="X-Embed-Token",
        description="Optional embed token — includes its scoped dataset layers when valid for this map.",
    ),
    db: AsyncSession = Depends(get_db),
) -> SharedMapResponse:
    """Get a shared map by token. Optionally authenticated for non-public layers.

    Emits ``Content-Security-Policy: frame-ancestors
    'self' [<allowed_origins>...]`` on the response, derived from the active
    EmbedToken for this map. When no EmbedToken exists or allowed_origins is
    empty, defaults to ``frame-ancestors 'self'``. The SecurityHeadersMiddleware
    respects this route-level CSP and skips emitting X-Frame-Options: DENY.

    ``X-Embed-Token`` grants access to layers in the token's scope.
    """
    user_roles = await get_user_roles(db, user) if user is not None else set()
    result = await get_shared_map(
        db,
        token,
        user=user,
        user_roles=user_roles,
        embed_token=embed_token,
        request=request,
    )
    # 404/410 arms are exempt from the credential
    # rule — the share token addresses the resource, identity only widens
    # which layers come back, so a dead credential can't change these answers.
    if result is None:
        raise HTTPException(status_code=404, detail="Shared map not found")
    if result == "expired":
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="This shared map link has expired or been revoked",
        )
    map_data, layers, allowed_origins, embed_authorized = result

    # The success arm IS covered: identity decides which layers come back, so a
    # bearer that failed to resolve silently narrows the response. An embed token
    # that authorized a real scope makes it noise; anything else 401s.
    if not embed_authorized:
        reject_unresolvable_credentials(request, user)

    response.headers["Content-Security-Policy"] = _build_frame_ancestors(
        allowed_origins
    )
    return SharedMapResponse(
        **map_data, layers=layers, reader_theme=current_reader_theme()
    )


@router.get(
    "/{map_id}/visibility-check/",
    response_model=VisibilityCheckResponse,
    summary="Check which layers a map's audience cannot see",
)
async def visibility_check_endpoint(
    map_id: uuid.UUID,
    user: Identity = Depends(require_permission("edit_metadata")),
    db: AsyncSession = Depends(get_db),
) -> VisibilityCheckResponse:
    """Check which layers a map's audience can't see. Informational only.

    Owner-or-admin, since the answer names datasets that read access alone
    must not reveal. Unreadable maps answer 404; readable non-owners get 403.
    """
    map_obj = await get_map(db, map_id)
    if map_obj is None:
        raise HTTPException(status_code=404, detail="Map not found")
    roles = await check_map_ownership(map_obj, user, db)
    non_public_names = await validate_public_visibility(db, map_id, user)
    gaps = await map_group_layer_gaps(db, map_obj, user, "admin" in roles)
    return VisibilityCheckResponse(
        non_public_datasets=non_public_names,
        has_non_public=len(non_public_names) > 0,
        hidden_from_groups=gaps,
    )


@router.head("/{map_id}/style.json", include_in_schema=False)
@router.get(
    "/{map_id}/style.json",
    responses={
        # The 200 schema stays open, since a hand-typed mirror drifts. One
        # shape is pinned: the sprite form, both of which /maps/import accepts.
        200: {
            "description": (
                "A complete MapLibre style document for the saved map. Its "
                "shape is governed by the MapLibre Style Specification "
                "(https://maplibre.org/maplibre-style-spec/) and is not "
                "mirrored field-by-field in this contract. One guarantee "
                "beyond the spec: `sprite` is emitted in the array form "
                "`[{id, url}]` and GeoLens icon names carry the `geolens:` "
                "prefix. "
                "With `sprite=url`, `sprite` is instead the URL string of "
                "/maps/sprites/geolens-prefixed, whose entries carry the same "
                "prefix, and nothing else changes. POST /maps/import accepts "
                "both, so exported documents round-trip."
            ),
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        # Without this, openapi-typescript renders the open
                        # object as Record<string, never>.
                        "additionalProperties": True,
                        "description": (
                            "MapLibre style document "
                            "(https://maplibre.org/maplibre-style-spec/)"
                        ),
                    }
                }
            },
        },
        403: FORBIDDEN_RESPONSE,
    },
    summary="Export a map as a MapLibre style",
)
async def export_map_style_endpoint(
    map_id: uuid.UUID,
    request: Request,
    sprite: Literal["url"] | None = Query(
        None,
        description=(
            "`url` writes `sprite` as a plain URL string naming a sprite whose "
            "entries keep the `geolens:` prefix, for clients that read only the "
            "Mapbox style spec's string form, such as Esri's vector tile "
            "layer. Omit it for the MapLibre array form."
        ),
    ),
    user: Identity | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Export a saved map as a complete MapLibre style JSON document."""
    tenant_id = getattr(getattr(request, "state", None), "tenant_id", None)
    if is_multi_tenant() and tenant_id is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tenant context is required for map style export",
        )
    map_obj, layer_tuples, _, _ = await get_map_with_layers(db, map_id)
    if map_obj is None:
        raise HTTPException(status_code=404, detail="Map not found")
    await check_map_access(db, map_obj, user)
    layer_tuples = await filter_layer_rows_by_dataset_visibility(db, layer_tuples, user)
    layers = _layers_from_tuples(layer_tuples)
    style = build_maplibre_style(
        map_obj,
        layers,
        mvt_source_layer_prefix=tenant_data_schema(tenant_id),
        terrain_dataset_ids=await terrain_dataset_ids_visible_to(
            db, map_obj.terrain_config, [layer.dataset_id for layer in layers], user
        ),
        app_url=await get_browser_reachable_app_url(db, request=request),
        api_url=await get_browser_reachable_api_url(db, request=request),
        plain_sprite=sprite == "url",
    )
    return JSONResponse(
        content=style,
        media_type="application/json",
        headers={"Cache-Control": "private, no-store"},
    )


def _app_link(app_url: str | None, path: str) -> str | None:
    """``path`` on the app URL a person on another machine can open."""
    return f"{app_url}{path}" if app_url else None


@router.get(
    "/{map_id}/share/",
    response_model=ShareTokenResponse | None,
    summary="Get a map's share token",
)
async def get_map_share_token_endpoint(
    map_id: uuid.UUID,
    request: Request,
    user: Identity = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
) -> ShareTokenResponse | None:
    """Return the active share token for a map, or null if none exists."""
    map_obj = await get_map(db, map_id)
    if map_obj is None:
        raise HTTPException(status_code=404, detail="Map not found")
    await check_map_ownership(map_obj, user, db)
    token_obj = await get_active_share_token(db, map_id)
    if token_obj is None:
        return None
    return ShareTokenResponse(
        token=token_obj.token_hint,
        share_url=None,
        viewer_url=_app_link(
            await get_browser_reachable_app_url(db, request=request), f"/maps/{map_id}"
        ),
        expires_at=token_obj.expires_at,
        is_active=token_obj.is_active,
    )


async def _shared_link(
    db: AsyncSession, request: Request, user: Identity, token_obj: MapShareToken
) -> ShareTokenResponse:
    """Audit the share and answer with its link. Call before the commit: the
    raw token exists only in this response, so an app URL lookup that fails
    afterwards would strand a token nobody can read."""
    map_id = token_obj.map_id
    await audit_emit(
        db,
        AuditEvent(
            user_id=user.id,
            action="map.share",
            resource_type="map",
            resource_id=map_id,
            details={"token_hint": token_obj.token_hint},
            ip_address=request.client.host if request.client else None,
        ),
    )
    app_url = await get_browser_reachable_app_url(db, request=request)
    raw_token = getattr(token_obj, "_raw_token", None)
    return ShareTokenResponse(
        token=raw_token or token_obj.token_hint,
        share_url=f"/m/{raw_token}" if raw_token else None,
        share_url_absolute=_app_link(app_url, f"/m/{raw_token}") if raw_token else None,
        viewer_url=_app_link(app_url, f"/maps/{map_id}"),
        expires_at=token_obj.expires_at,
        is_active=token_obj.is_active,
    )


@router.post(
    "/{map_id}/share/",
    response_model=ShareTokenResponse,
    summary="Create a map share token",
)
async def share_map_endpoint(
    map_id: uuid.UUID,
    request: Request,
    body: ShareTokenRequest | None = Body(default=None),
    user: Identity = Depends(require_permission("edit_metadata")),
    db: AsyncSession = Depends(get_db),
) -> ShareTokenResponse:
    """Create or retrieve a share token for a public map."""
    map_obj = await get_map(db, map_id)
    if map_obj is None:
        raise HTTPException(status_code=404, detail="Map not found")
    await check_map_ownership(map_obj, user, db)
    if map_obj.visibility not in ANONYMOUS_MAP_VISIBILITIES:
        raise HTTPException(status_code=400, detail="Map must be public before sharing")
    # A new expiry on a live link could end it early. Locked first, as
    # create_share_token locks, so the check and the write see the same token.
    if body and (body.expires_at is not None or body.expires_in_days is not None):
        await lock_map_layers(db, map_id)
        live = await get_active_share_token(db, map_id)
        if live is not None and (
            live.expires_at is None or live.expires_at > datetime.now(timezone.utc)
        ):
            refuse_publish_key(db, "A publish key can't change a share link's expiry")
    # A new link's row references its creator's account.
    expect_caller_row(db, user)
    try:
        token_obj = await create_share_token(
            db,
            map_id,
            user.id,
            expires_at=body.expires_at if body else None,
            expires_in_days=body.expires_in_days if body else None,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    response = await _shared_link(db, request, user, token_obj)
    await db.commit()
    return response


@router.post(
    "/{map_id}/share/rotate/",
    response_model=ShareTokenRotatedResponse,
    summary="Rotate a map share link",
)
async def rotate_map_share_endpoint(
    map_id: uuid.UUID,
    request: Request,
    user: Identity = Depends(require_permission("edit_metadata")),
    db: AsyncSession = Depends(get_db),
) -> ShareTokenRotatedResponse:
    """Replace a public map's active share link and, if it has one, its active embed token.

    The link keeps an expiry that hasn't passed and loses one that has. The embed
    token is replaced as rotating it alone would replace it: the new one keeps its
    name and allowed origins and lasts 30 days. The old tokens stop working in the
    same transaction, and a refused rotation leaves both as they were.
    """
    map_obj = await get_map(db, map_id)
    if map_obj is None:
        raise HTTPException(status_code=404, detail="Map not found")
    await check_map_ownership(map_obj, user, db)
    # Every lock comes before the first write, in an embed token mint's order.
    await lock_map_layers(db, map_id)
    await lock_layer_datasets(db, map_id)
    expect_caller_row(db, user)
    # A visibility change takes the map row too, so this reads the last one.
    await db.refresh(map_obj, ["visibility"])
    if map_obj.visibility not in ANONYMOUS_MAP_VISIBILITIES:
        raise HTTPException(status_code=400, detail="Map must be public before sharing")
    if await get_active_share_token(db, map_id) is None:
        raise HTTPException(status_code=404, detail="No active share token found")
    with mint_refusals():
        embed_token = await rotate_embed_token(db, request, map_id, user.id)
        await revoke_share_token_by_map(db, map_id)
        token_obj = await create_share_token(db, map_id, user.id)
    await audit_emit(
        db,
        AuditEvent(
            user_id=user.id,
            action="map.revoke_share",
            resource_type="map",
            resource_id=map_id,
            details={},
            ip_address=request.client.host if request.client else None,
        ),
    )
    link = await _shared_link(db, request, user, token_obj)
    await db.commit()
    return ShareTokenRotatedResponse(**link.model_dump(), embed_token=embed_token)


@router.patch(
    "/{map_id}/share/",
    response_model=ShareTokenResponse,
    summary="Update a map share token",
)
async def update_map_share_token_endpoint(
    map_id: uuid.UUID,
    body: ShareTokenRequest,
    request: Request,
    user: Identity = Depends(require_permission("edit_metadata")),
    db: AsyncSession = Depends(get_db),
) -> ShareTokenResponse:
    """Update expiration on an existing share token. Owner or admin only.

    A fixed-day preset is always available. Null clears expiration.
    """
    map_obj = await get_map(db, map_id)
    if map_obj is None:
        raise HTTPException(status_code=404, detail="Map not found")
    await check_map_ownership(map_obj, user, db)
    try:
        token_obj = await update_share_token(
            db,
            map_id,
            body.expires_at,
            expires_in_days=body.expires_in_days,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if token_obj is None:
        raise HTTPException(status_code=404, detail="No active share token found")
    await audit_emit(
        db,
        AuditEvent(
            user_id=user.id,
            action="map.update_share_token",
            resource_type="map",
            resource_id=map_id,
            details={
                "expires_at": (
                    token_obj.expires_at.isoformat() if token_obj.expires_at else None
                )
            },
            ip_address=request.client.host if request.client else None,
        ),
    )
    await db.commit()
    return ShareTokenResponse(
        token=token_obj.token_hint,
        share_url=None,
        expires_at=token_obj.expires_at,
        is_active=token_obj.is_active,
    )


@router.delete(
    "/{map_id}/share/",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Revoke a map share token",
)
async def revoke_map_share_endpoint(
    map_id: uuid.UUID,
    request: Request,
    user: Identity = Depends(require_permission("edit_metadata")),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Revoke share token(s) for a map. Owner or admin only."""
    map_obj = await get_map(db, map_id)
    if map_obj is None:
        raise HTTPException(status_code=404, detail="Map not found")
    await check_map_ownership(map_obj, user, db)
    revoked_share = await revoke_share_token_by_map(db, map_id)
    revoked_embed = await revoke_embed_tokens_by_map(db, map_id)
    if not revoked_share and not revoked_embed:
        raise HTTPException(
            status_code=404,
            detail="No active share or embed token found",
        )
    await audit_emit(
        db,
        AuditEvent(
            user_id=user.id,
            action="map.revoke_share",
            resource_type="map",
            resource_id=map_id,
            details={},
            ip_address=request.client.host if request.client else None,
        ),
    )
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
