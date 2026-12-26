import json
from collections.abc import Awaitable, Callable

from fastapi import (
    APIRouter,
    Depends,
    File,
    HTTPException,
    Request,
    Response,
    UploadFile,
    status,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import get_db
from app.core.identity import Identity
from app.modules.auth.dependencies import require_mode_permission, require_permission
from app.modules.catalog.maps.schemas import MapIconListResponse, MapIconResponse
from app.modules.catalog.maps.sprites import (
    SpriteIndex,
    build_sprite_index,
    build_sprite_png,
    create_icon_asset,
    get_icon_content,
    list_icons,
    sprite_etag,
)
from app.modules.catalog.maps.service import map_asset_publication
from app.modules.catalog.maps.style_import import GEOLENS_SPRITE_ID
from app.platform.binary_response import binary_response
from app.platform.http.ranges import stored_object_response
from app.standards.ogc.errors import ERROR_RESPONSES_PUBLIC, FORBIDDEN_RESPONSE

router = APIRouter()

require_icon_catalog_admin = require_mode_permission(
    single_tenant="edit_metadata", multi_tenant="manage_tenants"
)


@router.get("/icons", response_model=MapIconListResponse, summary="List map icons")
async def list_map_icons_endpoint(
    _user: Identity = Depends(require_permission("edit_metadata")),
    db: AsyncSession = Depends(get_db),
) -> MapIconListResponse:
    """List reusable default and uploaded map icons."""
    return MapIconListResponse(icons=await list_icons(db))


@router.post(
    "/icons",
    response_model=MapIconResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Upload a map icon",
)
async def upload_map_icon_endpoint(
    file: UploadFile = File(...),
    user: Identity = Depends(require_icon_catalog_admin),
    db: AsyncSession = Depends(get_db),
) -> MapIconResponse:
    """Upload a reusable SVG or PNG icon for symbol layers."""
    content = await file.read()
    # The icon bytes and the row that names them publish together; write and
    # commit sit in different functions, so the ledger is threaded through
    # create_icon_asset.
    async with map_asset_publication() as publication:
        try:
            asset = await create_icon_asset(
                db,
                filename=file.filename,
                content_type=file.content_type,
                content=content,
                created_by=user.id,
                publication=publication,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        # Settle on the commit, keeping the refresh below out of scope: a
        # refresh failure after a successful commit would delete an icon the
        # committed row references. Mark before awaiting, so a commit that made
        # the row durable but wasn't acknowledged deletes nothing either.
        publication.committing()
        await db.commit()
        publication.settled()
    await db.refresh(asset)
    return next(icon for icon in await list_icons(db) if icon.id == str(asset.id))


@router.get(
    "/icons/{icon_id}/asset",
    response_class=Response,
    responses={
        200: binary_response("The icon image", "image/png", "image/svg+xml"),
        403: FORBIDDEN_RESPONSE,
    },
    summary="Get a map icon image",
)
async def get_map_icon_asset_endpoint(
    icon_id: str,
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Serve an uploaded or bundled icon asset by stable icon ID.

    SVG responses carry Content-Security-Policy
    ``default-src 'none'; sandbox`` so an uploaded SVG cannot fetch other
    origins, run scripts, or read auth cookies even if validation is bypassed
    in the future. Browsers (Chromium, Firefox) honor the sandbox directive on
    image/svg+xml responses. PNG responses use the global SecurityHeadersMiddleware
    default ``frame-ancestors 'self'``.
    """
    icon = await get_icon_content(db, icon_id)
    if icon is None:
        raise HTTPException(status_code=404, detail="Icon not found")
    content, media_type = icon
    headers = {"Cache-Control": "public, max-age=3600"}
    if media_type == "image/svg+xml":
        headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
    return Response(content=content, media_type=media_type, headers=headers)


# Sprites are anonymous, unauthenticated reads. FastAPI's `responses=`
# merge is additive, so nesting under `router` (inheriting
# ERROR_RESPONSES_WRITE) would leak a 401/403/409 these routes never emit.
sprites_router = APIRouter(
    prefix="/maps", tags=["Maps"], responses=ERROR_RESPONSES_PUBLIC
)


async def _sprite_response(
    request: Request,
    db: AsyncSession,
    read: Callable[[], Awaitable[bytes]],
    media_type: str,
) -> Response:
    # Every use asks again, so a new icon shows at once and a cached picture is
    # never read with a newer index.
    return await stored_object_response(
        request,
        read,
        etag=await sprite_etag(db),
        media_type=media_type,
        cache_control="no-cache",
    )


@sprites_router.get(
    "/sprites/geolens.json",
    response_model=SpriteIndex,
    summary="Get the GeoLens sprite index",
)
@sprites_router.get("/sprites/geolens@2x.json", include_in_schema=False)
async def get_geolens_sprite_index_endpoint(
    request: Request, db: AsyncSession = Depends(get_db)
) -> Response:
    """Serve the stable GeoLens sprite JSON index."""

    async def read() -> bytes:
        return json.dumps(await build_sprite_index(db)).encode()

    return await _sprite_response(request, db, read, "application/json")


@sprites_router.get(
    "/sprites/geolens-prefixed.json",
    response_model=SpriteIndex,
    summary="Get the GeoLens sprite index with prefixed names",
)
@sprites_router.get("/sprites/geolens-prefixed@2x.json", include_in_schema=False)
async def get_prefixed_sprite_index_endpoint(
    request: Request, db: AsyncSession = Depends(get_db)
) -> Response:
    """Serve the GeoLens sprite index with each name prefixed ``geolens:``.

    A ``style.json?sprite=url`` export names this sprite as a plain string, so
    its image names keep the prefix the array form's sprite id gives them.
    """

    async def read() -> bytes:
        index = await build_sprite_index(db)
        prefixed = {f"{GEOLENS_SPRITE_ID}:{name}": cell for name, cell in index.items()}
        return json.dumps(prefixed).encode()

    return await _sprite_response(request, db, read, "application/json")


@sprites_router.get(
    "/sprites/geolens.png",
    response_class=Response,
    responses={200: binary_response("The sprite sheet", "image/png")},
    summary="Get the GeoLens sprite sheet",
)
@sprites_router.get(
    "/sprites/geolens-prefixed.png",
    response_class=Response,
    responses={200: binary_response("The sprite sheet", "image/png")},
    summary="Get the GeoLens sprite sheet for the prefixed index",
)
@sprites_router.get("/sprites/geolens@2x.png", include_in_schema=False)
@sprites_router.get("/sprites/geolens-prefixed@2x.png", include_in_schema=False)
async def get_geolens_sprite_png_endpoint(
    request: Request, db: AsyncSession = Depends(get_db)
) -> Response:
    """Serve the generated GeoLens sprite sheet for stable icon IDs."""
    return await _sprite_response(
        request, db, lambda: build_sprite_png(db), "image/png"
    )
