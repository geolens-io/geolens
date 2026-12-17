"""Public, non-secret settings read endpoints."""

from __future__ import annotations

import structlog
from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import validate_privacy_url_shape
from app.core.dependencies import get_db
from app.core.edition import get_edition
from app.core.persistent_config import (
    BRANDING_SHOW_BADGE,
    ENABLE_DATASET_EDITING,
    ENABLED_PLUGINS,
    MAP_DEFAULTS,
    POPUP_MEDIA_LOADING,
    PRIVACY_URL,
    REQUIRE_METADATA_FOR_PUBLISH,
    RESTRICT_PUBLIC_VISIBILITY,
    get_cached_basemap_proxy_rate_limit,
)
from app.modules.settings.basemaps import list_public_basemaps
from app.platform.ratelimit import limiter
from app.modules.settings.schemas import (
    BasemapPublicResponse,
    BrandingResponse,
    EditionInfoResponse,
    FeatureFlagsResponse,
    POPUP_MEDIA_LOADING_MODES,
    MapDefaultsResponse,
)

logger = structlog.stdlib.get_logger(__name__)

router = APIRouter(prefix="/settings", tags=["Admin"])


def _basemap_proxy_rate_limit(_request: Request | None = None) -> str:
    """Per-IP rate limit for the public basemap endpoint (caps key replay)."""
    return f"{get_cached_basemap_proxy_rate_limit()}/minute"


@router.get("/edition", response_model=EditionInfoResponse, include_in_schema=False)
@router.get(
    "/edition/",
    response_model=EditionInfoResponse,
    # Neutral summary: the auto-derived "Edition Info" label is banned public
    # copy (scripts/deployed_surface_gate.json); operationId and path unchanged.
    summary="Get runtime capabilities",
)
async def edition_info() -> EditionInfoResponse:
    """Return runtime capability metadata. Public, no auth required."""
    from app.core.tenancy import TENANCY_MODE_SINGLE, is_multi_tenant

    info = get_edition()
    return EditionInfoResponse(
        edition=info.edition,
        features=list(info.features),
        tenancy_mode="multi_tenant" if is_multi_tenant() else TENANCY_MODE_SINGLE,
    )


@router.get(
    "/feature-flags",
    response_model=FeatureFlagsResponse,
    include_in_schema=False,
    summary="Get feature flags",
)
@router.get(
    "/feature-flags/", response_model=FeatureFlagsResponse, summary="Get feature flags"
)
async def get_feature_flags(
    db: AsyncSession = Depends(get_db),
) -> FeatureFlagsResponse:
    """Return public feature flags (no auth required)."""
    popup_media = await POPUP_MEDIA_LOADING.get(db)
    return FeatureFlagsResponse(
        popup_media_loading=popup_media
        if popup_media in POPUP_MEDIA_LOADING_MODES
        else "ask",
        enable_dataset_editing=await ENABLE_DATASET_EDITING.get(db),
        require_metadata_for_publish=await REQUIRE_METADATA_FOR_PUBLISH.get(db),
        restrict_public_visibility=await RESTRICT_PUBLIC_VISIBILITY.get(db),
    )


@router.get(
    "/branding",
    response_model=BrandingResponse,
    include_in_schema=False,
    summary="Get branding",
)
# privacy_url rides this endpoint though its PersistentConfig lives on the
# "general" tab: GET /settings/branding/ is the one public, pre-auth config
# bundle (login/register need it before a session exists). The shape is
# re-checked here rather than trusting the admin-write or boot validator, so a
# row written before either existed never reaches the login page as an
# unvalidated <a href>.
@router.get("/branding/", response_model=BrandingResponse, summary="Get branding")
async def get_branding(
    db: AsyncSession = Depends(get_db),
) -> BrandingResponse:
    """Return branding configuration (public, no auth required).

    The active ``BrandingExtension`` provides initial defaults for branding
    keys. PersistentConfig overrides take precedence when set. Community
    advertises read-only ``show_badge`` only; badge-removal writes and
    additional branding keys are restricted controls.
    """
    from app.platform.extensions import get_branding_extension

    defaults = get_branding_extension().get_branding_defaults()
    persisted = await BRANDING_SHOW_BADGE.get(db)
    show_badge = (
        persisted if persisted is not None else bool(defaults.get("show_badge", True))
    )
    privacy_url = await PRIVACY_URL.get(db)
    if privacy_url:
        try:
            privacy_url = validate_privacy_url_shape(privacy_url)
        except ValueError:
            logger.warning(
                "settings.privacy_url.invalid_stored_value_dropped",
                message=(
                    "Stored privacy_url failed the shape check at read time; "
                    "dropping it instead of serving it as a login-page link."
                ),
            )
            privacy_url = ""
    return BrandingResponse(show_badge=show_badge, privacy_url=privacy_url or None)


@router.get(
    "/basemaps",
    response_model=list[BasemapPublicResponse],
    include_in_schema=False,
    summary="Get basemaps",
)
@router.get(
    "/basemaps/", response_model=list[BasemapPublicResponse], summary="Get basemaps"
)
@limiter.limit(_basemap_proxy_rate_limit)
async def get_basemaps(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> list[BasemapPublicResponse]:
    """Return the configured basemap list (public, no auth required).

    Basemaps with ``{api_key}`` in the URL are filtered out when no key is
    configured.  When a key IS set the placeholder is resolved server-side.
    The response uses ``BasemapPublicResponse`` which excludes ``api_key``.

    The resolved ``url`` field intentionally
    includes the substituted ``api_key`` value when configured. Client-side
    tile-provider keys (Mapbox, Stadia, MapTiler) are designed for browser
    exposure and the frontend MUST receive them to load tiles. Do NOT put a
    backend-only provider key in this field. Rotate the key in the
    provider dashboard if it is misused. Rate-limited via
    ``_basemap_proxy_rate_limit`` to cap replay-cost from anonymous clients.
    """
    del request
    return await list_public_basemaps(db)


@router.get(
    "/map-defaults",
    response_model=MapDefaultsResponse,
    include_in_schema=False,
    summary="Get map defaults",
)
@router.get(
    "/map-defaults/", response_model=MapDefaultsResponse, summary="Get map defaults"
)
async def get_map_defaults(
    db: AsyncSession = Depends(get_db),
) -> MapDefaultsResponse:
    """Return the default map center and zoom (public, no auth required)."""
    return MapDefaultsResponse(**(await MAP_DEFAULTS.get(db)))


@router.get(
    "/enabled-plugins",
    response_model=list[str] | None,
    include_in_schema=False,
    summary="Get enabled plugins",
)
@router.get(
    "/enabled-plugins/", response_model=list[str] | None, summary="Get enabled plugins"
)
async def get_enabled_plugins(
    db: AsyncSession = Depends(get_db),
) -> list[str] | None:
    """Return enabled plugin IDs. null = no restriction (all shown), [] = none, [...ids] = only those."""
    return await ENABLED_PLUGINS.get(db)
