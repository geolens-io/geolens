"""Settings API endpoints: unified admin settings, public basemaps/map-defaults/tile-config."""

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, NoReturn
from urllib.parse import urlsplit

import structlog
from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.audit.service import AuditEvent, audit_emit
from app.core.identity import Identity
from app.modules.auth.dependencies import require_mode_permission
from app.modules.auth.oauth import service as oauth_service
from app.modules.auth.oauth.sign_in_methods import get_public_providers
from app.modules.auth.oauth.schemas import (
    OAuthProviderCreate,
    OAuthProviderResponse,
    OAuthProviderUpdate,
)
from app.core.ai_credentials import anthropic_configured
from app.core.config import settings as app_settings
from app.core.dependencies import get_client_ip, get_db
from app.core.edition import is_enterprise
from app.core.persistent_config import (
    EMBEDDING_DIMS,
    EMBEDDING_MODEL,
    ENTERPRISE_ONLY_TABS,
    LLM_MODEL,
    LLM_MODEL_LIGHT,
    LLM_PROVIDER,
    PASSWORD_LOGIN_ENABLED,
    _registry,
    apply_side_effects_batch,
    prospective_settings,
    provider_model_kwargs,
    is_unset_model,
)
from app.platform.ratelimit import limiter
from app.platform.story_frames import own_frame_host, parse_frame_hosts
from app.core.public_urls import (
    _is_env_only,
    get_public_api_url,
    get_public_app_url,
    get_shareable_app_url,
)
from app.core.db.models import AppSetting
from app.core.db.tenant_schema import tenant_data_schema
from app.core.tenancy import is_multi_tenant
from app.modules.settings.schemas import (
    SETTING_VALIDATORS,
    ApiKeyStatusResponse,
    ConfigModeResponse,
    DetectEmbeddingDimsResponse,
    EnterpriseTabsResponse,
    NotificationStatusResponse,
    NotificationTestChannelResult,
    NotificationTestResponse,
    SettingItem,
    SettingsAllResponse,
    SettingsResetRequest,
    SettingsUpdateRequest,
    TileConfigResponse,
)
from app.standards.ogc.errors import (
    BAD_GATEWAY_RESPONSE,
    CONFLICT_RESPONSE,
    EMBEDDING_CHANGE_CONFLICT_RESPONSE,
    EMBEDDING_REBUILD_UNAVAILABLE_RESPONSE,
    ERROR_RESPONSES_AUTH,
    FieldValidationError,
)
from app.modules.settings.router_public import router as public_router

# Channel functions are imported at module level so tests can monkeypatch at
# `app.modules.settings.router.send_email` / `.post_webhook` (same discipline
# as app.platform.notifications.env_sink).
from app.platform.notifications.smtp_channel import send_email  # noqa: E402
from app.platform.notifications.webhook_channel import post_webhook  # noqa: E402

if TYPE_CHECKING:
    from app.processing.embeddings.service import CommittedEmbeddingPair

logger = structlog.stdlib.get_logger(__name__)

require_settings_admin = require_mode_permission(
    single_tenant="manage_settings", multi_tenant="manage_tenants"
)

router = APIRouter(prefix="/settings", tags=["Admin"], responses=ERROR_RESPONSES_AUTH)


def _validate_setting(key: str, value: object) -> object:
    """Run permission and custom validators for a setting key. Returns validated value."""
    if key == "role_permissions":
        from app.modules.auth.permissions import validate_permission_matrix

        validate_permission_matrix(value)

    validator = SETTING_VALIDATORS.get(key)
    if validator is not None:
        value = validator(value)

    return value


# Settings whose custom validators raise only code-owned text: field names,
# limits and fixed sentences, including when a library call they make fails.
# Any other validator can quote what was typed (a log level, a domain
# pattern, a nested pydantic error), so its message is replaced with a fixed
# one.
_FIXED_MESSAGE_VALIDATORS = frozenset(
    {
        "access_token_expire_minutes",
        "audit_retention_days",
        "basemap_proxy_rate_limit",
        "cors_allowed_origins",
        "embedding_base_url",
        "embedding_dims",
        "embedding_model",
        "enabled_plugins",
        "global_rate_limit",
        "llm_model",
        "login_rate_limit",
        "max_ai_tokens_per_user_per_day",
        "max_datasets_per_user",
        "max_storage_bytes_per_user",
        "max_story_image_mb_per_user",
        "ogc_items_max_page_size",
        "openai_base_url",
        "previous_versions_kept",
        "public_api_url",
        "public_base_url",
        "refresh_token_expire_days",
        "semantic_search_rate_limit",
        "tile_cache_ttl",
        "upload_max_size_mb",
    }
)
_INVALID_VALUE = "invalid value."
# The permission-matrix messages that name no role; the others quote a role
# name, which is a key the caller chose.
_FIXED_PERMISSION_MESSAGES = frozenset(
    {
        "Permission matrix must be a dict",
        "Permission matrix must include 'admin' role",
        "Permission matrix role 'admin' must be an object",
        "Cannot remove manage_users from admin role (lockout prevention)",
        "Cannot remove manage_settings from admin role (lockout prevention)",
    }
)
# Pydantic types whose ``msg`` is a custom validator's text rather than
# pydantic's own fixed wording.
_CUSTOM_MESSAGE_TYPES = frozenset({"value_error", "assertion_error"})


def _setting_refused(key: str, exc: Exception) -> FieldValidationError:
    """The 422 for a refused value of the registered setting ``key``.

    Neither the detail nor the field errors carry the submitted value.
    """
    from pydantic import ValidationError as PydanticValidationError

    loc: list[str | int] = ["body", "settings", key]
    if isinstance(exc, PydanticValidationError):
        errors = exc.errors(
            include_input=False, include_context=False, include_url=False
        )
        message = "; ".join(
            _INVALID_VALUE if e["type"] in _CUSTOM_MESSAGE_TYPES else e["msg"]
            for e in errors
        )
        # Context is read separately for the numeric limits ``errors`` keeps.
        entries = [(loc, str(e["type"]), e.get("ctx")) for e in exc.errors()]
    elif key == "role_permissions":
        message = str(exc)
        if "manage_tenants" in message:
            message = "manage_tenants cannot be granted by stored roles."
        elif message not in _FIXED_PERMISSION_MESSAGES:
            message = (
                "a role in the permission matrix is malformed or holds a "
                "capability only the admin role may hold."
            )
        entries = [(loc, "value_error", None)]
    else:
        message = str(exc) if key in _FIXED_MESSAGE_VALIDATORS else _INVALID_VALUE
        entries = [(loc, "value_error", None)]
    return FieldValidationError(
        detail=f"Validation error for '{key}': {message}",
        field_errors=entries,
    )


def _canonicalize_setting_value(key: str, value: object, cfg: object) -> object:
    """Run setting validation in the safe order and map failures to HTTP 422."""
    from pydantic import ValidationError as PydanticValidationError

    # Permission invariants must see the canonical booleans produced by the
    # adapter. Other custom validators intentionally pre-normalize their input.
    if key != "role_permissions":
        try:
            value = _validate_setting(key, value)
        except (ValueError, TypeError) as exc:
            raise _setting_refused(key, exc) from exc

    try:
        value = cfg._adapter.validate_python(value)
    except PydanticValidationError as exc:
        raise _setting_refused(key, exc) from exc

    if key == "role_permissions":
        try:
            value = _validate_setting(key, value)
        except (ValueError, TypeError) as exc:
            raise _setting_refused(key, exc) from exc
    return value


_registry_by_key: dict[str, object] | None = None


def _get_registry_map() -> dict[str, object]:
    """Return a cached key→PersistentConfig lookup."""
    global _registry_by_key
    if _registry_by_key is None:
        _registry_by_key = {cfg.key: cfg for cfg in _registry}
    return _registry_by_key


def _require_enterprise_for_key(key: str) -> None:
    """Raise 404 if a setting key belongs to an enterprise-only tab.

    Returns 404 (not 403, no detail body) to match ``require_enterprise()`` —
    community callers can't distinguish "key does not exist" from "key
    requires enterprise", preventing both feature leakage and enumeration.
    """
    from app.core.edition import is_enterprise

    if is_enterprise():
        return
    cfg = _get_registry_map().get(key)
    if cfg is not None and cfg.tab in ENTERPRISE_ONLY_TABS:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)


async def _probe_base_url(
    db: AsyncSession, provider_ext: object, requested: dict[str, object]
) -> object:
    """Endpoint the probe should call, honoring a URL this request publishes.

    With neither URL key in the request, this is
    ``resolve_runtime_config(db)["base_url"]``. With either present, the
    provider's chain (EMBEDDING_BASE_URL -> OPENAI_BASE_URL -> None) is
    reproduced from the request where set, so clearing one falls through to
    the other exactly as it will once the batch commits.

    ``resolve_runtime_config`` is deliberately skipped on that branch: it
    reads COMMITTED configuration (the value being replaced) and raises when
    that value is a stale row bound to a different destination.
    """
    if not ({"embedding_base_url", "openai_base_url"} & requested.keys()):
        runtime_config = await provider_ext.resolve_runtime_config(db)  # type: ignore[attr-defined]
        return runtime_config.get("base_url")

    from app.core.ai_credentials import bind_openai_credential_base_url
    from app.core.persistent_config import EMBEDDING_BASE_URL, OPENAI_BASE_URL

    embedding_url = (
        requested["embedding_base_url"]
        if "embedding_base_url" in requested
        else await EMBEDDING_BASE_URL.get_uncached(db)
    )
    openai_url = (
        requested["openai_base_url"]
        if "openai_base_url" in requested
        else await OPENAI_BASE_URL.get_uncached(db)
    )
    return bind_openai_credential_base_url(
        str(embedding_url or openai_url or "") or None, purpose="embedding"
    )


async def _probe_embedding_dims_for_model(
    db: AsyncSession, model: str, requested: dict[str, object]
) -> int:
    """Ask the provider for the natural output width of an explicitly named model.

    ``probe_embedding_dimensions`` resolves the model from PersistentConfig,
    so it can only probe an ALREADY-published model. ``update_settings`` needs
    the width of the model it's about to publish, before anything commits, so
    the name is passed in rather than read back.

    The endpoint comes from ``requested`` too: everything the probe resolves
    must describe the configuration being published, not the one being
    replaced.

    Raises:
        EmbeddingUnavailableError: no embedding provider is configured, or the
            provider answered with an empty vector.
        Exception: whatever the provider SDK raises for a failed call.
    """
    from app.platform.extensions import get_embedding_provider
    from app.processing.embeddings.service import EmbeddingUnavailableError

    if not app_settings.openai_api_key:
        raise EmbeddingUnavailableError(
            "Embedding generation requires an OpenAI-compatible API key."
        )

    provider_ext = get_embedding_provider("openai_compatible")
    # dimensions=None discovers the model's natural width. `model` has no
    # fallback to the runtime default on purpose: this path is only reached
    # when the request names embedding_model, and the default IS the committed
    # EMBEDDING_MODEL, so falling back would probe the model being replaced.
    vectors = await provider_ext.embed(
        texts=["dimension probe"],
        model=model,
        dimensions=None,
        base_url=await _probe_base_url(db, provider_ext, requested),
        timeout=30.0,
    )
    embedding = vectors[0] if vectors else []
    if not embedding:
        raise EmbeddingUnavailableError(
            f"Embedding probe for model '{model}' returned empty vector."
        )
    return len(embedding)


async def _detect_dims_for_requested_model(
    db: AsyncSession, model: str, requested: dict[str, object]
) -> int:
    """Probe ``model`` for ``update_settings``, mapping failures to HTTP status.

    Same mapping as POST /settings/detect-embedding-dims: a missing provider is
    a 422, any other provider failure is a 502. Both are raised BEFORE anything
    is committed, so a failed probe leaves the previous model/dimension pair
    exactly as it was.
    """
    from app.processing.embeddings.service import EmbeddingUnavailableError

    try:
        return await _probe_embedding_dims_for_model(db, model, requested)
    except EmbeddingUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                f"Cannot detect the dimension count for embedding model '{model}': "
                f"{exc} Send embedding_dims alongside embedding_model to publish "
                "the pair explicitly."
            ),
        ) from exc
    except Exception as exc:  # broad: third-party embedding SDK can throw provider-specific errors; map to 502
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=(
                f"Embedding probe for model '{model}' failed: {exc}. Neither "
                "embedding_model nor embedding_dims was changed."
            ),
        ) from exc


async def _rebuild_column_or_503(
    db: AsyncSession,
    new_dims: int,
    previous: "CommittedEmbeddingPair",
    *,
    user_id: uuid.UUID,
    ip_address: str | None,
    others_kept: str | None = None,
) -> None:
    """Resize the vector column to a committed width; a failed rebuild is a 503.

    ``others_kept`` is appended to the 503 detail when the request also
    changed settings that stay committed after the embedding pair is restored.
    """
    from app.processing.embeddings.service import (
        EmbeddingColumnRebuildError,
        rebuild_column_or_restore,
    )

    try:
        await rebuild_column_or_restore(
            db, new_dims, previous, user_id=user_id, ip_address=ip_address
        )
    except EmbeddingColumnRebuildError as exc:
        detail = f"{exc} {others_kept}" if others_kept else str(exc)
        raise HTTPException(status_code=503, detail=detail) from exc


_PUT_LOCKOUT_DETAIL = (
    "Cannot disable password login while no SSO provider is enabled "
    "— enable an OAuth provider first"
)
_RESET_LOCKOUT_DETAIL = (
    "Cannot reset password login to disabled while no SSO provider "
    "is enabled — enable an OAuth provider first"
)


async def _refuse_password_lockout(
    db: AsyncSession, detail: str, *, lock_rows: bool
) -> None:
    """422 when no provider the sign-in page offers is enabled.

    ``lock_rows`` row-locks the enabled providers (FOR UPDATE) for the rest of
    the transaction; without it this is a read-only early answer.
    """
    if lock_rows:
        enabled = await oauth_service.lock_enabled_providers(db)
    else:
        enabled = await get_public_providers(db)
    if not enabled:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=detail
        )


_PROVIDER_SLUG_CONSTRAINT = "oauth_providers_slug_key"


def _provider_refused(
    exc: oauth_service.OAuthProviderConfigurationError,
) -> HTTPException:
    """The 422 for a refused provider configuration, naming the field at fault."""
    if exc.field is None:
        return HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        )
    return FieldValidationError(
        detail=str(exc), field_errors=[(["body", exc.field], "value_error", None)]
    )


async def _refuse_duplicate_slug(
    db: AsyncSession, exc: IntegrityError, slug: str | None
) -> NoReturn:
    """409 when the unique slug index refused the write; other violations re-raise."""
    await db.rollback()
    if _PROVIDER_SLUG_CONSTRAINT not in str(exc.orig):
        raise exc
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=f"Another provider already uses the slug '{slug}'. Choose a different slug.",
    ) from None


@asynccontextmanager
async def _embedding_change(db: AsyncSession, needed: bool) -> AsyncIterator[None]:
    """Hold the embedding change lock when ``needed``; a change already running is a 409.

    In env-only mode the write is refused with the 403 PersistentConfig.set()
    gives, before lock contention could turn it into a 409.
    """
    if needed and _is_env_only():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Configuration locked to environment variables",
        )
    from app.processing.embeddings.service import (
        EmbeddingChangeBusyError,
        embedding_change_lock,
    )

    try:
        async with embedding_change_lock(needed, db=db):
            yield
    except EmbeddingChangeBusyError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc


# Trailing slash is canonical (in OpenAPI); the no-slash form is a hidden alias
# because api/main.py sets redirect_slashes=False.
@router.get(
    "/all",
    response_model=SettingsAllResponse,
    include_in_schema=False,
    summary="Get all settings",
)
@router.get("/all/", response_model=SettingsAllResponse, summary="Get all settings")
async def get_all_settings(
    request: Request,
    _user: Identity = Depends(require_settings_admin),
    db: AsyncSession = Depends(get_db),
) -> SettingsAllResponse:
    """Return all settings grouped by tab with source indicators (admin only)."""
    from app.core.edition import is_enterprise

    env_only = _is_env_only()
    enterprise = is_enterprise()

    result = await db.execute(select(AppSetting.key, AppSetting.value))
    db_settings: dict[str, object] = {}
    for row in result.all():
        raw = row[1]
        # AppSetting.value is JSONB — unwrap the stored scalar wrapper
        db_settings[row[0]] = (
            raw if not isinstance(raw, dict) or "v" not in raw else raw["v"]
        )
    db_settings = {k: v for k, v in db_settings.items() if not is_unset_model(k, v)}
    db_keys = set(db_settings.keys())
    # Model defaults follow the provider from this same read.
    provider = (
        LLM_PROVIDER.env_default
        if env_only
        else str(db_settings.get(LLM_PROVIDER.key, LLM_PROVIDER.env_default))
    )

    tabs: dict[str, list[SettingItem]] = {}
    for cfg in _registry:
        if not enterprise and cfg.tab in ENTERPRISE_ONLY_TABS:
            continue
        if cfg.key == "public_app_url":
            value = await get_public_app_url(db, request=request)
        elif cfg.key == "public_api_url":
            value = await get_public_api_url(db, request=request)
        elif not env_only and cfg.key in db_settings:
            # In ENV_ONLY_CONFIG mode PersistentConfig.get short-circuits to
            # env_default and DB rows are dead data, so resolving from
            # db_settings would surface stale overrides that are NOT in effect.
            value = db_settings[cfg.key]
        elif cfg in (LLM_MODEL, LLM_MODEL_LIGHT):
            value = await cfg.default_for(db, provider)
        else:
            value = await cfg.resolved_default(db)

        if env_only:
            source = "env_only"
        elif cfg.key in db_keys:
            source = "overridden"
        else:
            source = "default"

        item = SettingItem(
            key=cfg.key,
            value=value,
            source=source,
            label=cfg.label,
            # Lets the UI say what a reset puts back, and tell one that changes
            # the live width from one that only drops an equal override. The
            # public addresses follow the request once reset, so the plain
            # default would name the wrong one.
            default_value=(
                await cfg.resolved_default(db)
                if cfg is EMBEDDING_DIMS
                or (
                    source == "overridden"
                    and cfg.key not in ("public_app_url", "public_api_url")
                )
                else None
            ),
        )
        tabs.setdefault(cfg.tab, []).append(item)

    return SettingsAllResponse(env_only=env_only, tabs=tabs)


@router.get(
    "/enterprise-tabs",
    response_model=EnterpriseTabsResponse,
    include_in_schema=False,
)
@router.get(
    "/enterprise-tabs/",
    response_model=EnterpriseTabsResponse,
    # Neutral summary: the auto-derived "Get Enterprise Only Tabs" label is
    # banned public copy; operationId and path unchanged.
    summary="List restricted settings tabs",
)
async def get_enterprise_only_tabs(
    _user: Identity = Depends(require_settings_admin),
) -> EnterpriseTabsResponse:
    """Return the canonical list of restricted Settings tab keys.

    The frontend AdminSidebar uses this to avoid rendering tabs that the
    current runtime does not expose. The backend write gate uses the same set
    to reject writes to restricted settings, keeping UI and API behavior
    aligned.
    """
    # Sort for stable JSON output (downstream tests rely on deterministic order)
    return EnterpriseTabsResponse(tabs=sorted(ENTERPRISE_ONLY_TABS))


# The empty path "" registers PUT /settings (prefix-only, no trailing slash).
@router.put(
    "",
    response_model=SettingsAllResponse,
    include_in_schema=False,
    summary="Update settings",
)
@router.put(
    "/",
    response_model=SettingsAllResponse,
    responses={
        409: EMBEDDING_CHANGE_CONFLICT_RESPONSE,
        503: EMBEDDING_REBUILD_UNAVAILABLE_RESPONSE,
    },
    summary="Update settings",
)
@limiter.limit("30/minute")
async def update_settings(
    body: SettingsUpdateRequest,
    request: Request,
    user: Identity = Depends(require_settings_admin),
    db: AsyncSession = Depends(get_db),
) -> SettingsAllResponse:
    """Update one or more settings (admin only). Returns updated settings."""
    registry_map = _get_registry_map()

    # Validate ALL keys before applying any side effect, so an
    # invalid key raises 400/422 with nothing persisted.
    #   Pass 1 — validate every key (unknown-key check, enterprise gate,
    #            custom validators, TypeAdapter validation).
    #   Pass 2 — apply all validated values (commit=False per key, single
    #            commit at the end).
    validated_settings: dict[str, object] = {}
    for key, value in body.settings.items():
        cfg = registry_map.get(key)
        if cfg is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Unknown setting key: {key}",
            )

        _require_enterprise_for_key(key)

        validated_settings[key] = _canonicalize_setting_value(key, value, cfg)

    if "story_frame_hosts" in validated_settings:
        new_app_url = validated_settings.get("public_app_url")
        own_host = (
            urlsplit(str(new_app_url)).hostname
            if new_app_url
            else await own_frame_host(db)
        )
        try:
            parse_frame_hosts(
                validated_settings["story_frame_hosts"], own_host=own_host
            )
        except ValueError as exc:
            raise _setting_refused("story_frame_hosts", exc) from exc

    # Answered read-only before the lock as well, so the lockout 422 never
    # depends on lock contention; the row-locked check below is authoritative.
    disables_password_login = validated_settings.get("password_login_enabled") is False
    if disables_password_login:
        await _refuse_password_lockout(db, _PUT_LOCKOUT_DETAIL, lock_rows=False)

    # A model the request repeats skips the probe below, so the model check
    # has to sit under the lock too; otherwise a concurrent change could pair
    # the repeated model with another model's width.
    async with _embedding_change(
        db,
        "embedding_model" in validated_settings
        or "embedding_dims" in validated_settings,
    ):
        # Publish embedding_model and its detected width atomically: the probe
        # runs before the provider row locks and the batch commit, so its result
        # joins the same batch and a reader never sees the new model beside the
        # old dimension count (or a failed probe leaves both untouched).
        #
        # Folding the width into validated_settings puts auto-detect on the SAME
        # commit-and-rebuild path as an explicit embedding_dims, avoiding a
        # detected width persisting while the vector column keeps the old one.
        #
        # Probed ahead of the SSO guard (which row-locks OAuth providers) so a
        # provider network call doesn't serialize unrelated provider mutations
        # behind those locks. The whole validated batch is handed to the probe,
        # not just the model, since a PUT can change the endpoint too (see
        # _probe_base_url).
        if (
            "embedding_model" in validated_settings
            and "embedding_dims" not in validated_settings
            # In ENV_ONLY_CONFIG mode every cfg.set() below raises 403, so probing
            # would only burn a provider call on a request that cannot land.
            and not _is_env_only()
        ):
            requested_model = str(validated_settings["embedding_model"])
            # Uncached on purpose: a stale cache entry naming the requested model
            # would skip the probe and publish that model with an unrelated width.
            if requested_model != await EMBEDDING_MODEL.get_uncached(db):
                validated_settings["embedding_dims"] = _canonicalize_setting_value(
                    "embedding_dims",
                    await _detect_dims_for_requested_model(
                        db, requested_model, validated_settings
                    ),
                    registry_map["embedding_dims"],
                )

        # Lockout guard: refuse to disable password login when zero enabled
        # OAuth providers exist. Runs AFTER Pass-1 validation but BEFORE the
        # apply loop so nothing persists on rejection. Row-locks the enabled
        # providers (FOR UPDATE) so a concurrent provider-disable/delete is
        # serialized against this check and the two can't together remove the
        # last provider. See oauth_service.lock_enabled_providers.
        if disables_password_login:
            await _refuse_password_lockout(db, _PUT_LOCKOUT_DETAIL, lock_rows=True)

        # The rollback source for the column rebuild below. A request that
        # publishes both halves rolls back both, or a failed rebuild would leave
        # the new model beside the old width.
        embedding_before = None
        if "embedding_dims" in validated_settings:
            from app.processing.embeddings.service import read_committed_embedding_pair

            embedding_before = await read_committed_embedding_pair(
                db, with_model="embedding_model" in validated_settings
            )

        ip = get_client_ip(request)
        # Registry order writes the provider before a model whose blank value
        # resets against it; audits record the values from before the batch.
        ordered = sorted(
            validated_settings, key=lambda k: _registry.index(registry_map[k])
        )
        snapshot = await prospective_settings(db, validated_settings)
        before = {key: await registry_map[key].get(db) for key in ordered}
        for key in ordered:
            await registry_map[key].set(
                db,
                validated_settings[key],
                user_id=user.id,
                ip_address=ip,
                commit=False,
                old_value=before[key],
                **provider_model_kwargs(registry_map[key], snapshot),
            )

        await db.commit()

        # set(commit=False) defers side effects (cache invalidation, _on_change
        # hooks, rate-limit warm) so a rollback can't leave process-local state
        # diverged from the DB. Apply them in one eviction now the batch is
        # durable, so the cache never holds a partly evicted batch.
        await apply_side_effects_batch(
            [(registry_map[key], value) for key, value in validated_settings.items()]
        )

        # An auto-detected width reaches this branch too, added to
        # validated_settings above, so the column follows every published width.
        if embedding_before is not None:
            await _rebuild_column_or_503(
                db,
                int(validated_settings["embedding_dims"]),
                embedding_before,
                user_id=user.id,
                ip_address=ip,
                others_kept=(
                    "The other settings in the request were saved."
                    if set(validated_settings) - {"embedding_dims", "embedding_model"}
                    else None
                ),
            )

    # Re-read through get_all_settings() on purpose: this handler can persist
    # values the request body doesn't name (auto-detected embedding_dims, a
    # rebuild rollback, validator coercion from .set()), and the response also
    # carries the request-derived public URLs.
    return await get_all_settings(request=request, _user=user, db=db)


@router.post(
    "/reset",
    response_model=SettingsAllResponse,
    include_in_schema=False,
    summary="Reset settings to defaults",
)
@router.post(
    "/reset/",
    response_model=SettingsAllResponse,
    responses={
        409: EMBEDDING_CHANGE_CONFLICT_RESPONSE,
        503: EMBEDDING_REBUILD_UNAVAILABLE_RESPONSE,
    },
    summary="Reset settings to defaults",
)
@limiter.limit("30/minute")
async def reset_settings(
    body: SettingsResetRequest,
    request: Request,
    user: Identity = Depends(require_settings_admin),
    db: AsyncSession = Depends(get_db),
) -> SettingsAllResponse:
    """Reset one or more settings to their defaults (admin only). Returns updated settings."""
    registry_map = _get_registry_map()

    # Resolve and authorize the complete batch before staging any deletes. A
    # later unknown or restricted key therefore cannot leave earlier resets
    # committed as a partial request.
    configs_to_reset = []
    for key in body.keys:
        cfg = registry_map.get(key)
        if cfg is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Unknown setting key: {key}",
            )
        _require_enterprise_for_key(key)
        configs_to_reset.append(cfg)
    # Registry order resets the provider before the model settings that resolve
    # against it.
    configs_to_reset.sort(key=_registry.index)

    # Answered read-only before the lock as well, so the lockout 422 never
    # depends on lock contention; the row-locked check below is authoritative.
    disables_password_login = (
        PASSWORD_LOGIN_ENABLED in configs_to_reset
        and PASSWORD_LOGIN_ENABLED.env_default is False
    )
    if disables_password_login:
        await _refuse_password_lockout(db, _RESET_LOCKOUT_DETAIL, lock_rows=False)

    # Taken before the provider row locks below, so this request never waits
    # for the lock's connection while holding locks another write may wait on.
    async with _embedding_change(
        db, EMBEDDING_DIMS in configs_to_reset or EMBEDDING_MODEL in configs_to_reset
    ):
        # Reset is another way to change the effective password-login value and
        # must enforce the same final-state lockout invariant as PUT/import. Hold
        # the provider locks through the settings transaction so a concurrent IdP
        # disable/delete cannot race this check.
        if disables_password_login:
            await _refuse_password_lockout(db, _RESET_LOCKOUT_DETAIL, lock_rows=True)

        embedding_before = None
        if EMBEDDING_DIMS in configs_to_reset:
            from app.processing.embeddings.service import read_committed_embedding_pair

            embedding_before = await read_committed_embedding_pair(
                db, with_model=EMBEDDING_MODEL in configs_to_reset
            )

        ip = get_client_ip(request)
        snapshot = await prospective_settings(
            db, {cfg.key: cfg.env_default for cfg in configs_to_reset}
        )
        before = [await cfg.get(db) for cfg in configs_to_reset]
        for cfg, old_value in zip(configs_to_reset, before):
            await cfg.reset(
                db,
                user_id=user.id,
                ip_address=ip,
                commit=False,
                old_value=old_value,
                **provider_model_kwargs(cfg, snapshot),
            )

        # The setting deletes and their audit rows form one transaction. Runtime
        # caches/hooks are changed only after that transaction is durable, and in
        # one step so no reader sees a half-reset batch.
        await db.commit()
        await apply_side_effects_batch(
            [(cfg, cfg.env_default) for cfg in configs_to_reset]
        )

        # The rebuild compares against the live column, so resetting a width
        # that is already in effect only repairs a column left at another one.
        if embedding_before is not None:
            await _rebuild_column_or_503(
                db,
                EMBEDDING_DIMS.env_default,
                embedding_before,
                user_id=user.id,
                ip_address=ip,
                others_kept=(
                    "The other settings in the request were reset."
                    if set(configs_to_reset) - {EMBEDDING_DIMS, EMBEDDING_MODEL}
                    else None
                ),
            )

    # Re-read on purpose, as in update_settings: the post-reset state can
    # differ from the request where a derivation (public_app_url/public_api_url)
    # runs at response-build time in get_all_settings.
    return await get_all_settings(request=request, _user=user, db=db)


@router.get(
    "/api-key-status",
    response_model=ApiKeyStatusResponse,
    include_in_schema=False,
    summary="Get LLM provider key status",
)
@router.get(
    "/api-key-status/",
    response_model=ApiKeyStatusResponse,
    summary="Get LLM provider key status",
)
async def get_api_key_status(
    _user: Identity = Depends(require_settings_admin),
) -> ApiKeyStatusResponse:
    """Return which LLM providers are configured (without exposing values)."""
    return ApiKeyStatusResponse(
        anthropic_configured=anthropic_configured(),
        anthropic_platform=app_settings.anthropic_platform,
        openai_configured=bool(app_settings.openai_api_key),
    )


@router.post(
    "/detect-embedding-dims",
    response_model=DetectEmbeddingDimsResponse,
    include_in_schema=False,
    summary="Detect embedding dimensions",
)
@router.post(
    "/detect-embedding-dims/",
    response_model=DetectEmbeddingDimsResponse,
    responses={502: BAD_GATEWAY_RESPONSE},
    summary="Detect embedding dimensions",
)
async def detect_embedding_dims(
    _user: Identity = Depends(require_settings_admin),
    db: AsyncSession = Depends(get_db),
) -> DetectEmbeddingDimsResponse:
    """Probe the configured embedding model and return its output dimensions."""
    from app.processing.embeddings.service import (
        EmbeddingUnavailableError,
        probe_embedding_dimensions,
    )

    try:
        dims = await probe_embedding_dimensions(db)
    except EmbeddingUnavailableError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(e)
        )
    except Exception as e:  # broad: third-party embedding SDK can throw provider-specific errors; map to 502
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Embedding probe failed: {e}",
        )

    return DetectEmbeddingDimsResponse(dimensions=dims)


@router.get(
    "/notifications/status",
    response_model=NotificationStatusResponse,
    include_in_schema=False,
    summary="Get notification channel status",
)
@router.get(
    "/notifications/status/",
    response_model=NotificationStatusResponse,
    summary="Get notification channel status",
)
async def get_notification_status(
    _user: Identity = Depends(require_settings_admin),
) -> NotificationStatusResponse:
    """Return which notification channels are configured (booleans only — no secrets).

    Mirrors get_api_key_status: returns presence flags derived from env/settings
    without ever echoing the SMTP password, webhook URL, or webhook secret
    without secrets.
    """
    return NotificationStatusResponse(
        notifications_enabled=app_settings.notifications_enabled,
        smtp_configured=bool(app_settings.smtp_host),
        webhook_configured=bool(app_settings.notification_webhook_url),
    )


@router.post(
    "/notifications/test",
    response_model=NotificationTestResponse,
    include_in_schema=False,
    summary="Send a test notification",
)
@router.post(
    "/notifications/test/",
    response_model=NotificationTestResponse,
    summary="Send a test notification",
)
async def send_test_notification(
    request: Request,
    user: Identity = Depends(require_settings_admin),
    db: AsyncSession = Depends(get_db),
) -> NotificationTestResponse:
    """Send a canned test notification through each configured channel (admin only).

    Mirrors detect_embedding_dims: admin-gated probe that reports per-channel
    reachable/error in a 200 body without leaking secrets or raising 5xx on a
    bad channel.

    Per-channel approach (not EnvConfiguredNotificationSink.deliver) is used so
    each channel's success/failure is captured in its own
    NotificationTestChannelResult for display in the admin UI.
    """
    from app.platform.extensions.protocols import Notification

    test_notification = Notification(
        event_type="test",
        subject="GeoLens test notification",
        body="This is a test notification from GeoLens settings.",
        data={"source": "admin-test-send"},
    )

    # Master toggle: if notifications are disabled, report immediately.
    if not app_settings.notifications_enabled:
        return NotificationTestResponse(
            sent=False,
            channels=[],
            message="Notifications are disabled (NOTIFICATIONS_ENABLED=false).",
        )

    channel_fns: list[tuple[str, object]] = []
    if app_settings.smtp_host:
        channel_fns.append(("smtp", send_email))
    if app_settings.notification_webhook_url:
        channel_fns.append(("webhook", post_webhook))

    if not channel_fns:
        return NotificationTestResponse(
            sent=False,
            channels=[],
            message="No notification channel is configured.",
        )

    results: list[NotificationTestChannelResult] = []
    any_ok = False

    for name, channel_fn in channel_fns:
        try:
            await channel_fn(test_notification)  # type: ignore[call-arg]
            results.append(
                NotificationTestChannelResult(channel=name, ok=True, error=None)
            )
            any_ok = True
        except (
            Exception
        ) as exc:  # broad: per-channel isolation; channel failure → 200 body, not 5xx
            # Safe error string: exception TYPE name + short class-level message only.
            # NEVER interpolate exc.args or str(exc) — those may echo the SMTP
            # password, webhook URL, or webhook secret.
            safe_error = f"{type(exc).__name__}: channel delivery failed"
            results.append(
                NotificationTestChannelResult(channel=name, ok=False, error=safe_error)
            )

    message = (
        "Test notification sent successfully."
        if any_ok
        else "Test notification failed on all configured channels."
    )

    await audit_emit(
        db,
        AuditEvent(
            user_id=user.id,
            action="notification.test_sent",
            resource_type="settings",
            resource_id=None,
            details={
                "channels": [r.channel for r in results],
                "any_ok": any_ok,
            },
            ip_address=get_client_ip(request),
        ),
    )
    # This endpoint's session isn't auto-committed, so without an explicit
    # commit the test-send audit row is lost.
    await db.commit()

    return NotificationTestResponse(sent=any_ok, channels=results, message=message)


@router.get(
    "/config-mode",
    response_model=ConfigModeResponse,
    include_in_schema=False,
    summary="Get the configuration mode",
)
@router.get(
    "/config-mode/",
    response_model=ConfigModeResponse,
    summary="Get the configuration mode",
)
async def get_config_mode() -> ConfigModeResponse:
    """Return whether the app is in env-only config mode (public, no auth)."""
    return ConfigModeResponse(env_only=_is_env_only())


# Audit-log redaction lists. SECRET_FIELDS is authoritative for diffing
# old_values (includes the internal ``client_secret_encrypted`` column);
# SECRET_BODY_FIELDS is the user-input subset a request body can submit, so
# ``client_secret_encrypted`` is excluded.
SECRET_FIELDS = {"idp_certificate", "client_secret_encrypted", "client_secret"}
SECRET_BODY_FIELDS = {"idp_certificate", "client_secret"}


def _snapshot_provider(provider) -> dict:
    """Snapshot non-secret OAuth/SAML provider fields for audit-log diffing.

    Secret fields are NEVER included — they're flagged "<redacted>" by
    ``update_oauth_provider``'s body-detection loop or the SECRET_FIELDS
    check. Also avoids the deferred-load trap on community DBs lacking SAML
    columns: only attributes loaded by the default SELECT are read.
    """
    return {
        "group_claim": provider.group_claim,
        "group_role_mapping": provider.group_role_mapping,
        "default_role": provider.default_role,
        "enabled": provider.enabled,
        # SAML fields (deferred=True on the ORM), already loaded by the SAML
        # admin path's undefer_group("saml") or update endpoint's prior
        # get_provider_by_id(). Read from __dict__ to avoid an implicit
        # deferred load, which would raise MissingGreenlet on community DBs
        # lacking these columns.
        "idp_entity_id": provider.__dict__.get("idp_entity_id"),
        "idp_sso_url": provider.__dict__.get("idp_sso_url"),
        "sp_entity_id": provider.__dict__.get("sp_entity_id"),
    }


@router.get(
    "/oauth-providers",
    response_model=list[OAuthProviderResponse],
    include_in_schema=False,
    summary="List OAuth providers",
)
@router.get(
    "/oauth-providers/",
    response_model=list[OAuthProviderResponse],
    summary="List OAuth providers",
)
async def list_oauth_providers(
    _user: Identity = Depends(require_settings_admin),
    db: AsyncSession = Depends(get_db),
) -> list[OAuthProviderResponse]:
    """List all OAuth providers (admin only)."""
    providers = await oauth_service.list_providers(
        db, include_saml_fields=is_enterprise()
    )
    return [OAuthProviderResponse.model_validate(p) for p in providers]


@router.post(
    "/oauth-providers",
    response_model=OAuthProviderResponse,
    status_code=status.HTTP_201_CREATED,
    include_in_schema=False,
    summary="Create an OAuth provider",
)
@router.post(
    "/oauth-providers/",
    response_model=OAuthProviderResponse,
    status_code=status.HTTP_201_CREATED,
    responses={409: CONFLICT_RESPONSE},
    summary="Create an OAuth provider",
)
@limiter.limit("30/minute")
async def create_oauth_provider(
    body: OAuthProviderCreate,
    request: Request,
    user: Identity = Depends(require_settings_admin),
    db: AsyncSession = Depends(get_db),
) -> OAuthProviderResponse:
    """Create a new OAuth or SAML provider (admin only).

    Audit-log payload includes the full ``created`` snapshot with non-secret
    fields verbatim and ``<redacted>`` markers for secrets that were submitted
    in the request body.
    """
    try:
        provider = await oauth_service.create_provider(db, body)
    except oauth_service.OAuthProviderConfigurationError as exc:
        raise _provider_refused(exc) from exc
    except IntegrityError as exc:
        await _refuse_duplicate_slug(db, exc, body.slug)
    ip = get_client_ip(request)

    created_state = {
        "slug": provider.slug,
        "display_name": provider.display_name,
        "provider_type": provider.provider_type,
        "default_role": provider.default_role,
        "group_claim": provider.group_claim,
        "group_role_mapping": provider.group_role_mapping,
        "enabled": provider.enabled,
        # SAML fields — read body (input) values directly to avoid deferred
        # load on the just-created ORM instance; for OAuth providers this is
        # None (filtered out of the snapshot).
        "idp_entity_id": body.idp_entity_id,
        "idp_sso_url": body.idp_sso_url,
        "sp_entity_id": body.sp_entity_id,
    }
    # Mark the presence (NOT the value) of submitted secrets.
    if body.client_secret:
        created_state["client_secret"] = "<redacted>"
    if body.idp_certificate:
        created_state["idp_certificate"] = "<redacted>"

    await audit_emit(
        db,
        AuditEvent(
            user_id=user.id,
            action="oauth_provider.create",
            resource_type="oauth_provider",
            resource_id=provider.id,
            details={"slug": body.slug, "created": created_state},
            ip_address=ip,
        ),
    )
    await db.commit()
    return OAuthProviderResponse.model_validate(provider)


@router.put(
    "/oauth-providers/{provider_id}",
    response_model=OAuthProviderResponse,
    responses={409: CONFLICT_RESPONSE},
    summary="Update an OAuth provider",
)
@limiter.limit("30/minute")
async def update_oauth_provider(
    provider_id: uuid.UUID,
    body: OAuthProviderUpdate,
    request: Request,
    user: Identity = Depends(require_settings_admin),
    db: AsyncSession = Depends(get_db),
) -> OAuthProviderResponse:
    """Update an existing OAuth or SAML provider (admin only).

    Audit-log payload contains ``details.changes`` with per-field
    ``{"old": ..., "new": ...}`` diffs. Secret fields (idp_certificate,
    client_secret_encrypted, client_secret) are redacted as
    ``{"old": "<redacted>", "new": "<redacted>"}``.
    """
    provider = await oauth_service.get_provider_by_id(db, provider_id)
    if provider is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="OAuth provider not found"
        )
    if not is_enterprise() and provider.provider_type == "saml":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

    # Lockout guard mirroring update_settings: when password_login_enabled is
    # False and this update would disable the last enabled provider, refuse
    # before any persist. Row-locks the enabled providers FIRST, before reading
    # password_login_enabled, so a concurrent password-disable can't flip the
    # flag between read and write; counting from the locked set keeps the
    # decision consistent. See oauth_service.lock_enabled_providers.
    update_data = body.model_dump(exclude_unset=True)
    if update_data.get("enabled") is False:
        locked_provider_ids = await oauth_service.lock_enabled_providers(
            db, including=provider_id
        )
        # Cache-bypass read: a concurrent password-disable invalidates the cache
        # before its commit, so a stale `true` could be repopulated by another
        # reader; reading the committed DB value under the held lock avoids it.
        if provider_id in locked_provider_ids and not (
            await PASSWORD_LOGIN_ENABLED.get_uncached(db)
        ):
            enabled_others = [pid for pid in locked_provider_ids if pid != provider_id]
            if len(enabled_others) == 0:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=(
                        "Cannot disable the last SSO provider while password login is disabled "
                        "— enable another OAuth provider or re-enable password login first"
                    ),
                )

    # Snapshot non-secret fields BEFORE the update so we can diff old vs. new.
    old_values = _snapshot_provider(provider)

    try:
        provider = await oauth_service.update_provider(db, provider, body)
    except oauth_service.OAuthProviderConfigurationError as exc:
        raise _provider_refused(exc) from exc
    except IntegrityError as exc:
        await _refuse_duplicate_slug(db, exc, body.slug)

    # SECRET_FIELDS membership flips any matching field to
    # <redacted>/<redacted>, guarding against an old_values field that
    # includes a secret. _snapshot_provider reads only attributes the default
    # SELECT loads, avoiding a deferred lazy-load on community DBs missing SAML
    # columns.
    changes: dict[str, dict] = {}
    new_snapshot = _snapshot_provider(provider)
    for field, old in old_values.items():
        new = new_snapshot.get(field)
        if old != new:
            if field in SECRET_FIELDS:
                changes[field] = {"old": "<redacted>", "new": "<redacted>"}
            else:
                changes[field] = {"old": old, "new": new}

    # Detect secret-field changes via the body: they're not in old_values,
    # since secret old values are never logged, even pre-redaction. Only
    # user-input names: client_secret_encrypted never appears in
    # body.model_dump().
    body_dict = body.model_dump(exclude_unset=True)
    for secret_field in SECRET_BODY_FIELDS:
        if body_dict.get(secret_field) is not None:
            changes[secret_field] = {"old": "<redacted>", "new": "<redacted>"}

    ip = get_client_ip(request)
    await audit_emit(
        db,
        AuditEvent(
            user_id=user.id,
            action="oauth_provider.update",
            resource_type="oauth_provider",
            resource_id=provider.id,
            details={"slug": provider.slug, "changes": changes},
            ip_address=ip,
        ),
    )
    await db.commit()
    return OAuthProviderResponse.model_validate(provider)


@router.delete(
    "/oauth-providers/{provider_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete an OAuth provider",
)
@limiter.limit("30/minute")
async def delete_oauth_provider(
    provider_id: uuid.UUID,
    request: Request,
    user: Identity = Depends(require_settings_admin),
    db: AsyncSession = Depends(get_db),
) -> None:
    """Delete an OAuth or SAML provider (admin only).

    Audit-log payload contains a ``deleted`` snapshot with the pre-delete
    state — non-secret fields verbatim, secret fields marked ``<redacted>``
    if they were previously set; the same redaction applies to delete events.
    """
    provider = await oauth_service.get_provider_by_id(db, provider_id)
    if provider is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="OAuth provider not found"
        )

    # Lockout guard for delete, same policy and serialization as the update
    # guard above: deleting the last enabled SSO provider while password login
    # is disabled would lock everyone out. Only applies when the target, as
    # locked, is enabled and offered at sign-in.
    locked_provider_ids = await oauth_service.lock_enabled_providers(
        db, including=provider_id
    )
    if provider_id in locked_provider_ids:
        # Cache-bypass read (see update_oauth_provider): observe the committed
        # password_login_enabled under the held provider lock, not a stale cache.
        if not await PASSWORD_LOGIN_ENABLED.get_uncached(db):
            enabled_others = [pid for pid in locked_provider_ids if pid != provider_id]
            if len(enabled_others) == 0:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=(
                        "Cannot delete the last SSO provider while password login is disabled "
                        "— enable another OAuth provider or re-enable password login first"
                    ),
                )

    slug = provider.slug
    deleted_state = {
        "slug": provider.slug,
        "display_name": provider.display_name,
        "provider_type": provider.provider_type,
        "default_role": provider.default_role,
        "group_claim": provider.group_claim,
        "group_role_mapping": provider.group_role_mapping,
        "enabled": provider.enabled,
        "idp_entity_id": provider.__dict__.get("idp_entity_id"),
        "idp_sso_url": provider.__dict__.get("idp_sso_url"),
        "sp_entity_id": provider.__dict__.get("sp_entity_id"),
    }
    # Mark the presence of stored secrets; the existing row carries the
    # internal client_secret_encrypted column.
    if provider.client_secret_encrypted:
        deleted_state["client_secret"] = "<redacted>"
    if provider.__dict__.get("idp_certificate"):
        deleted_state["idp_certificate"] = "<redacted>"

    await oauth_service.delete_provider(db, provider)
    ip = get_client_ip(request)
    await audit_emit(
        db,
        AuditEvent(
            user_id=user.id,
            action="oauth_provider.delete",
            resource_type="oauth_provider",
            resource_id=provider_id,
            details={"slug": slug, "deleted": deleted_state},
            ip_address=ip,
        ),
    )
    await db.commit()


@public_router.get(
    "/tile-config",
    response_model=TileConfigResponse,
    include_in_schema=False,
    summary="Get tile configuration",
)
@public_router.get(
    "/tile-config/", response_model=TileConfigResponse, summary="Get tile configuration"
)
async def get_tile_config(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> TileConfigResponse:
    """Return tile delivery configuration (public, no auth required)."""
    # Not the resolver. This field's only consumer is share-URL generation
    # (frontend/src/lib/public-urls.ts), and a resolver-INFERRED value (an
    # ``/api``-stripped PUBLIC_API_URL, or request headers) is not the origin a
    # browser presents when it loads the embed shell, so /m/ and /card links
    # would point at a host that doesn't serve them. get_shareable_app_url
    # returns the middleware-validated ``tenant_public_origin`` for a hosted
    # tenant, or the explicit fleet setting; null when neither exists.
    public_app_url = await get_shareable_app_url(db, request=request)
    public_api_url = await get_public_api_url(db, request=request)
    tenant_id = getattr(getattr(request, "state", None), "tenant_id", None)
    mvt_source_layer_prefix = (
        None
        if is_multi_tenant() and tenant_id is None
        else tenant_data_schema(tenant_id)
    )
    return TileConfigResponse(
        cdn_base_url=app_settings.cdn_base_url,
        public_app_url=public_app_url,
        public_api_url=public_api_url,
        public_base_url=public_api_url,
        mvt_source_layer_prefix=mvt_source_layer_prefix,
    )
