"""PersistentConfig: generic class for settings with DB override, caching, and audit.

Each PersistentConfig instance represents a single configuration key. Values are
resolved in order: cache -> DB override -> env_default. When ENV_ONLY_CONFIG=true,
DB overrides are ignored and writes are blocked.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
import inspect
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Generic, TypeVar, cast

import structlog
from fastapi import HTTPException
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import Numeric, Text, case, func, literal, literal_column, select, text
from sqlalchemy import cast as sql_cast
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from app.platform.cache import advance_cache_generation, fenced_cache_key, get_cache
from app.platform.cache.provider import CacheProvider
from app.platform.audit import AuditEvent, audit_emit
from app.core.ai_credentials import anthropic_configured
from app.core.config import settings
from app.core.config_ai import DEFAULT_LLM_MODEL
from app.core.logging_config import apply_http_logger_levels
from app.core.public_urls import (
    PUBLIC_URL_KEYS,
    _is_env_only,
    invalidate_public_url_cache,
    resolve_public_api_url,
    resolve_public_app_url,
)
from app.core.db.models import AppSetting

logger = structlog.stdlib.get_logger(__name__)

T = TypeVar("T")

_CACHE_TTL = 30  # seconds
_CACHE_PREFIX = "config:"
# The strings pydantic's lax ``bool`` accepts, compared lowercased.
_LAX_TRUE_STRINGS = ("1", "on", "t", "true", "y", "yes")
_LAX_FALSE_STRINGS = ("0", "off", "f", "false", "n", "no")
# Marks an omitted ``old_value``; ``None`` is a real setting value.
_UNSET: Any = object()

_registry: list[PersistentConfig] = []

# Single source of truth for enterprise-only
# Settings tabs; the backend `_require_enterprise_for_key` gate, config
# import/export, and the frontend AdminSidebar all consult this set. Lives
# here so config_ops need not import settings/router.py at import time.
ENTERPRISE_ONLY_TABS = frozenset({"branding", "appearance"})


def _get_cache_safe() -> CacheProvider | None:
    """Return the cache provider or None if not yet initialized."""
    try:
        return get_cache()
    except RuntimeError:
        return None


# Sync cache for slowapi (cannot use async CacheProvider)
_sync_rate_limit_cache: dict[str, tuple[Any, float]] = {}
_DEFAULT_GLOBAL_RATE_LIMIT = 60
_DEFAULT_SEMANTIC_SEARCH_RATE_LIMIT = 30
_DEFAULT_BASEMAP_PROXY_RATE_LIMIT = 120
# Ceiling for the OGC Features `limit` page size, sized for clients that ask for
# 5000 features per map tile and don't follow `next`. The items route's
# geometry byte budget, not this ceiling, bounds the memory one page takes.
_DEFAULT_OGC_ITEMS_MAX_PAGE_SIZE = 5000


def _validate_or_fallback(cfg: PersistentConfig[T], raw: Any) -> tuple[T, bool]:
    """Validate `raw` against cfg's TypeAdapter; return (value, validated_ok).

    Used by `PersistentConfig.get()` on the DB-hit branch. On failure: logs a
    warning and returns `(cfg.env_default, False)` without raising or caching.

    Security: `exc.errors()` includes the offending input value. No
    registered config currently stores secrets — a future secret-containing
    key must scrub the `input` field before logging.
    """
    try:
        return cfg._adapter.validate_python(raw), True
    except ValidationError as exc:
        logger.warning(
            "persistent_config.validation_failed",
            key=cfg.key,
            errors=exc.errors(),
            action="fell_back_to_env_default",
        )
        return cfg.env_default, False


class PersistentConfig(Generic[T]):
    """A single configuration key with DB override, caching, and audit."""

    def __init__(
        self,
        key: str,
        *,
        type_: type[T],
        env_default: T | None = None,
        tab: str = "",
        label: str = "",
        env_default_factory: Any | None = None,
        cache: bool = True,
        fenced: bool,
    ) -> None:
        """``fenced`` keys its cache entry by the settings generation, for a
        setting that decides access: a value read before a change is never
        served after it, at the cost of one generation read per transaction.
        Other settings may be stale for up to the cache TTL."""
        self.key = key
        self._cache = cache
        self.fenced = fenced
        self._type = type_
        self._adapter: TypeAdapter[T] = TypeAdapter(type_)
        self._env_default_static = env_default
        self._env_default_factory = env_default_factory
        self.tab = tab
        self.label = label
        _registry.append(self)

    @property
    def env_default(self) -> T:
        """Resolve env_default: factory (dynamic) or static."""
        if self._env_default_factory is not None:
            return cast(T, self._env_default_factory())
        # ``None`` is a valid default for Optional settings (e.g.
        # ENABLED_PLUGINS = None means "all plugins enabled"), so we
        # intentionally cast rather than assert non-None here.
        return cast(T, self._env_default_static)

    async def resolved_default(
        self, db: AsyncSession, settings: Mapping[str, object] | None = None
    ) -> T:
        """The value this key takes when it has no override.

        ``settings`` is a prospective snapshot for keys whose default depends
        on other settings; this one doesn't.
        """
        return self.env_default

    async def get(self, db: AsyncSession) -> T:
        """Resolve effective value: env_only -> cache -> DB -> env_default."""
        if not self._cache:
            return await self.get_uncached(db)
        if _is_env_only():
            return self.env_default

        cache = _get_cache_safe()
        cache_key: str | None = f"{_CACHE_PREFIX}{self.key}"
        if cache is not None and self.fenced:
            cache_key = await fenced_cache_key(
                db, "settings", cache_key, tenant_scoped=False
            )
        if cache is not None and cache_key is not None:
            cached = await cache.get(cache_key)
            if cached is not None:
                self._update_sync_cache(cached)
                return cached

        result = await db.execute(
            select(AppSetting.value).where(AppSetting.key == self.key)
        )
        row = result.scalar_one_or_none()
        effective: T
        validated_ok = True  # default: cache-write OK (applies to env_default path)
        if row is not None:
            # AppSetting.value is JSONB -- unwrap the stored value
            unwrapped = row if not isinstance(row, dict) or "v" not in row else row["v"]
            effective, validated_ok = _validate_or_fallback(self, unwrapped)
        else:
            effective = self.env_default

        # On validation fallback, skip the cache write so the next read
        # re-hits the DB and re-logs until the corrupt row is fixed.
        if cache is not None and cache_key is not None and validated_ok:
            await cache.set(cache_key, effective, ttl=_CACHE_TTL)
        self._update_sync_cache(effective)
        return effective

    async def get_uncached(self, db: AsyncSession) -> T:
        """Resolve the effective value directly from the DB, bypassing the cache.

        The caller's transaction determines visibility. A read-only request
        sees its snapshot. Under READ COMMITTED, a guard such as the SSO
        lockout check sees changes committed before it acquired its lock,
        even if a concurrent cache fill still carries the previous value.
        """
        if _is_env_only():
            return self.env_default

        result = await db.execute(
            select(AppSetting.value).where(AppSetting.key == self.key)
        )
        row = result.scalar_one_or_none()
        if row is not None:
            unwrapped = row if not isinstance(row, dict) or "v" not in row else row["v"]
            effective, _ = _validate_or_fallback(self, unwrapped)
            return effective
        return self.env_default

    def committed_flag(self) -> ColumnElement[bool]:
        """SQL for a boolean key's committed value, for a statement to embed.

        Gives the answer ``get_uncached`` would without a query of its own:
        the stored value, wrapped or raw, decoded as pydantic's lax ``bool``
        decodes it; no row or any other value reads as the env default.
        """
        default = literal(bool(self.env_default))
        if _is_env_only():
            return default
        stored = func.coalesce(AppSetting.value["v"], AppSetting.value)
        kind = func.jsonb_typeof(stored)
        as_text = stored.op("#>>", return_type=Text)(literal_column("'{}'::text[]"))
        spelled = func.lower(as_text)
        number = sql_cast(as_text, Numeric)
        decoded = case(
            (kind == "boolean", as_text == "true"),
            (
                kind == "string",
                case(
                    (spelled.in_(_LAX_TRUE_STRINGS), True),
                    (spelled.in_(_LAX_FALSE_STRINGS), False),
                ),
            ),
            # Nested so the cast only runs on a JSON number.
            (kind == "number", case((number == 1, True), (number == 0, False))),
        )
        committed = select(decoded).where(AppSetting.key == self.key)
        return func.coalesce(committed.scalar_subquery(), default)

    async def set(
        self,
        db: AsyncSession,
        value: T,
        *,
        user_id: uuid.UUID | None = None,
        ip_address: str | None = None,
        commit: bool = True,
        old_value: Any = _UNSET,
    ) -> None:
        """Upsert value into app_settings, audit, and invalidate cache.

        A batch passes ``old_value`` as read before its first write, so a key
        whose value depends on another key in the batch audits what was in
        effect before the batch.
        """
        if _is_env_only():
            raise HTTPException(
                status_code=403,
                detail="Configuration locked to environment variables",
            )

        if old_value is _UNSET:
            old_value = await self.get(db)

        result = await db.execute(select(AppSetting).where(AppSetting.key == self.key))
        existing = result.scalar_one_or_none()
        # Wrap value in a JSONB-friendly dict for non-dict types. AppSetting.value
        # is typed as dict JSONB, so cast the wrapped payload for mypy.
        stored: dict[str, Any] = (
            cast(dict[str, Any], value)
            if isinstance(value, (dict, list))
            else {"v": value}
        )
        if existing is None:
            db.add(AppSetting(key=self.key, value=stored))
        else:
            existing.value = stored

        if user_id is not None:
            await audit_emit(
                db,
                AuditEvent(
                    user_id=user_id,
                    action="update",
                    resource_type="setting",
                    details={
                        "setting_key": self.key,
                        "old_value": old_value,
                        "new_value": value,
                    },
                    ip_address=ip_address,
                ),
            )

        if commit:
            await db.commit()
            await self.apply_side_effects(value)
        # With commit=False, side effects are deferred to the
        # batching caller's terminal commit — running them pre-commit flips
        # runtime state (log level, rate limits) a rollback won't restore.

    async def apply_side_effects(self, value: T) -> None:
        """Post-commit cache invalidation + runtime hooks for a value change.

        Called automatically by set()/reset() when they own the commit. A
        caller batching with ``commit=False`` must not loop this per key —
        use ``apply_side_effects_batch`` after its terminal commit,
        never before it (see set() above).
        """
        await apply_side_effects_batch([(self, value)])

    def _apply_local_side_effects(self, value: T) -> None:
        """The process-local half of apply_side_effects.

        Deliberately synchronous: this runs once per key of a batch, and having
        no await in it is what keeps a whole batch's worth uninterleavable.
        """
        # Public-URL keys are also memoized in a separate 60s cache
        # in public_urls; clear it so the new value is reflected immediately.
        if self.key in PUBLIC_URL_KEYS:
            invalidate_public_url_cache()

        self._on_change(value)

        # Warm the sync cache with the NEW value; set() warmed it with the OLD
        # one (via get(db) above), so slowapi would keep enforcing the previous
        # limit for up to _CACHE_TTL per process.
        self._update_sync_cache(value)

    async def reset(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID | None = None,
        ip_address: str | None = None,
        commit: bool = True,
        old_value: Any = _UNSET,
        settings: Mapping[str, object] | None = None,
    ) -> None:
        """Delete DB override, reverting to env_default. Audit and invalidate cache.

        ``settings`` is the batch's prospective snapshot, so the audited new
        value is the default that takes effect once the whole batch commits.

        Pass ``commit=False`` to defer the DB commit to a caller's
        terminal commit (config-import overwrite mode), so a mid-import failure
        rolls the resets back instead of leaving settings wiped to defaults.
        """
        if _is_env_only():
            raise HTTPException(
                status_code=403,
                detail="Configuration locked to environment variables",
            )

        if old_value is _UNSET:
            old_value = await self.get(db)

        result = await db.execute(select(AppSetting).where(AppSetting.key == self.key))
        existing = result.scalar_one_or_none()
        if existing is not None:
            await db.delete(existing)

            if user_id is not None:
                await audit_emit(
                    db,
                    AuditEvent(
                        user_id=user_id,
                        action="reset",
                        resource_type="setting",
                        details={
                            "setting_key": self.key,
                            "old_value": old_value,
                            "new_value": await self.resolved_default(db, settings),
                        },
                        ip_address=ip_address,
                    ),
                )

            if commit:
                await db.commit()
                await self.apply_side_effects(self.env_default)
            # With commit=False the caller applies side effects
            # (with env_default) after its terminal commit — see set().

    def _on_change(self, value: T) -> None:
        """Override in subclasses for side effects on set()."""

    def _update_sync_cache(self, value: Any) -> None:
        """Update sync cache for rate-limit accessor if applicable."""
        if self.key in (
            "login_rate_limit",
            "global_rate_limit",
            # Also warm the two rate-limit knobs so slowapi picks up DB-overridden
            # values at request time instead of falling through to _DEFAULT_*.
            "semantic_search_rate_limit",
            "basemap_proxy_rate_limit",
        ):
            _sync_rate_limit_cache[self.key] = (value, time.monotonic())


async def apply_side_effects_batch(
    items: Sequence[tuple[PersistentConfig[Any], Any]],
) -> None:
    """Apply the post-commit side effects of a whole settings batch at once.
    Call only after the batch's commit.

    One advance of the settings generation moves every fenced key together: a
    reader whose transaction reads the new generation misses every entry
    cached under the old one, and a fill computed before the commit lands
    under the old one. Unfenced keys are evicted in one ``delete_many``, so a
    reader can still refill one with the pre-commit value for up to the TTL.
    When the advance fails, the fenced entries are evicted too and fall back
    to that same window.
    """
    if not items:
        return

    advanced = await advance_cache_generation("settings")
    cache = _get_cache_safe()
    if cache is not None:
        await cache.delete_many(*(f"{_CACHE_PREFIX}{cfg.key}" for cfg, _ in items))
        if not advanced and any(cfg.fenced for cfg, _ in items):
            # The generation didn't move, so readers still ask for the entries
            # filled before the commit.
            await cache.delete_pattern(f"{_CACHE_PREFIX}*:g*")

    for cfg, value in items:
        cfg._apply_local_side_effects(value)


class _LogLevelConfig(PersistentConfig[str]):
    def __init__(self, key: str, **kwargs: Any) -> None:
        # Hard-code type_=str for this subclass — the sole purpose of the
        # subclass is to attach a side effect hook for log level propagation.
        super().__init__(key, type_=str, **kwargs)

    def _on_change(self, value: str) -> None:
        logging.getLogger().setLevel(value.upper())
        # A runtime change moves the HTTP client loggers' floor too; see
        # apply_http_logger_levels().
        apply_http_logger_levels(value.upper())


REGISTRATION_ENABLED = PersistentConfig[bool](
    key="registration_enabled",
    type_=bool,
    env_default_factory=lambda: settings.registration_enabled,
    tab="auth",
    label="Registration Enabled",
    fenced=False,
)

# When self-serve registration is ON, email verification is the
# activation gate. Default True for the secure path; independent of
# REGISTRATION_ENABLED, which gates availability, not activation.
# SECURITY: with SMTP, this is NOT username-enumeration-safe — the
# /auth/register response is uniform, but a verification email sends only
# when the identity was free, letting a registrant infer it out-of-band.
# Mitigated by /register rate limiting, not eliminated.
EMAIL_VERIFICATION_REQUIRED = PersistentConfig[bool](
    key="email_verification_required",
    type_=bool,
    env_default_factory=lambda: settings.email_verification_required,
    tab="auth",
    label="Require Email Verification",
    fenced=False,
)

# Granted when a password sign-up activates by verifying its email. Admin
# approval names its own role, and SSO accounts use the provider's default_role.
REGISTRATION_DEFAULT_ROLE = PersistentConfig[str](
    key="registration_default_role",
    type_=str,
    env_default="viewer",
    tab="auth",
    label="Default Role for Self-Registration",
    fenced=False,
)


PUBLIC_BASE_URL = PersistentConfig[str](
    key="public_base_url",
    type_=str,
    env_default_factory=lambda: settings.public_base_url or "",
    tab="general",
    label="Public Base URL",
    fenced=False,
)

# PUBLIC_BASE_URL is the legacy alias for PUBLIC_API_URL, kept
# functional for backwards compatibility. Warn once at import time rather
# than per-request.
if settings.public_base_url:
    logger.warning(
        "config.public_base_url.deprecated",
        message=(
            "PUBLIC_BASE_URL is deprecated. Use PUBLIC_API_URL instead. "
            "PUBLIC_BASE_URL still resolves to PUBLIC_API_URL for backwards "
            "compatibility but will be removed in a future release."
        ),
        current_value_set=True,
    )

PUBLIC_APP_URL = PersistentConfig[str](
    key="public_app_url",
    type_=str,
    env_default_factory=lambda: resolve_public_app_url(
        settings.public_app_url,
        settings.public_api_url,
        settings.public_base_url,
    ),
    tab="general",
    label="Public App URL",
    fenced=False,
)

PUBLIC_API_URL = PersistentConfig[str](
    key="public_api_url",
    type_=str,
    env_default_factory=lambda: resolve_public_api_url(
        settings.public_app_url,
        settings.public_api_url,
        settings.public_base_url,
    ),
    tab="general",
    label="Public API URL",
    fenced=False,
)

# Per-instance privacy-policy link for the login/register pages.
# tab="general" (not "branding") deliberately: ENTERPRISE_ONLY_TABS gates the
# branding tab, and self-hosted community operators need this the most.
PRIVACY_URL = PersistentConfig[str](
    key="privacy_url",
    type_=str,
    env_default_factory=lambda: settings.privacy_url or "",
    tab="general",
    label="Privacy Policy URL",
    fenced=False,
)

LOG_LEVEL = _LogLevelConfig(
    key="log_level",
    env_default_factory=lambda: settings.log_level,
    tab="general",
    label="Log Level",
    fenced=False,
)


async def sync_log_level(session: AsyncSession) -> None:
    """Apply the stored log level when this process's root logger differs.

    ``_on_change`` runs only in the process that saved the setting; every
    other API worker and replica converges here from its periodic loop.
    """
    value = (await LOG_LEVEL.get(session)).upper()
    if logging.getLevelName(logging.getLogger().level) != value:
        LOG_LEVEL._on_change(value)


async def run_log_level_sync(interval_seconds: float = 30.0) -> None:
    """Keep this process's log level in step with the shared setting."""
    from app.core.db import async_session

    while True:
        try:
            async with async_session() as session:
                await sync_log_level(session)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # broad: the loop must survive a transient DB error
            logger.warning("log_level_sync_failed", error=str(exc))
        await asyncio.sleep(interval_seconds)


LOG_JSON = PersistentConfig[bool](
    key="log_json",
    type_=bool,
    env_default_factory=lambda: settings.log_json,
    tab="general",
    label="JSON Logging",
    fenced=False,
)

REQUIRE_METADATA_FOR_PUBLISH = PersistentConfig[bool](
    key="require_metadata_for_publish",
    type_=bool,
    env_default=False,
    tab="general",
    label="Require Metadata for Publishing",
    fenced=False,
)

ENABLE_DATASET_EDITING = PersistentConfig[bool](
    key="enable_dataset_editing",
    type_=bool,
    env_default=False,
    tab="general",
    label="Enable Dataset Editing",
    fenced=True,
)

# When ON, only admins may set `visibility: public` on datasets/
# maps (gate: `check_public_visibility_allowed` in catalog/authorization.py).
# Default OFF; fires only on a mutation that requests public, so existing
# public content is untouched.
RESTRICT_PUBLIC_VISIBILITY = PersistentConfig[bool](
    key="restrict_public_visibility",
    type_=bool,
    env_default=False,
    tab="general",
    label="Restrict Public Visibility to Admins",
    fenced=True,
)

# How feature popups load images and videos from other sites: "auto" asks first
# on public share links, embeds and for signed-out viewers, "ask" always asks,
# "always" loads at once. Read by anonymous viewers through /settings/feature-flags/.
POPUP_MEDIA_LOADING = PersistentConfig[str](
    key="popup_media_loading",
    type_=str,
    env_default="auto",
    tab="general",
    label="Popup Media Loading",
    fenced=False,
)

# Landing-first flag, default OFF. When ON, the frontend root
# guard redirects unauthenticated visitors from "/" to "/login" unless
# they've set the gl-guest-browse sessionStorage escape hatch.
LANDING_FIRST = PersistentConfig[bool](
    key="landing_first",
    type_=bool,
    env_default_factory=lambda: settings.landing_first,
    tab="auth",
    label="Login-as-Landing Page",
    fenced=False,
)

# Site-wide announcement banner. Disabled by default; empty text also means
# "no banner". The enabled flag lets admins stage/pause a message without
# deleting the text. Color is a frontend theme token name (warning | info |
# success | destructive); unknown values fall back to warning on the client.
BANNER_ENABLED = PersistentConfig[bool](
    key="banner_enabled",
    type_=bool,
    env_default_factory=lambda: settings.banner_enabled,
    tab="general",
    label="Site Banner Enabled",
    fenced=False,
)

BANNER_TEXT = PersistentConfig[str](
    key="banner_text",
    type_=str,
    env_default_factory=lambda: settings.banner_text,
    tab="general",
    label="Site Banner Text",
    fenced=False,
)

BANNER_COLOR = PersistentConfig[str](
    key="banner_color",
    type_=str,
    env_default_factory=lambda: settings.banner_color,
    tab="general",
    label="Site Banner Color",
    fenced=False,
)

ACCESS_TOKEN_EXPIRE_MINUTES = PersistentConfig[int](
    key="access_token_expire_minutes",
    type_=int,
    env_default_factory=lambda: settings.access_token_expire_minutes,
    tab="auth",
    label="Access Token Expiry (min)",
    fenced=False,
)

REFRESH_TOKEN_EXPIRE_DAYS = PersistentConfig[int](
    key="refresh_token_expire_days",
    type_=int,
    env_default_factory=lambda: settings.refresh_token_expire_days,
    tab="auth",
    label="Refresh Token Expiry (days)",
    fenced=False,
)

# None keeps audit rows forever; the admin validator enforces the minimum.
AUDIT_RETENTION_DAYS = PersistentConfig[int | None](
    key="audit_retention_days",
    type_=int | None,
    env_default=None,
    tab="general",
    label="Audit Log Retention (days)",
    fenced=False,
)

LOGIN_RATE_LIMIT = PersistentConfig[int](
    key="login_rate_limit",
    type_=int,
    env_default_factory=lambda: settings.login_rate_limit,
    tab="auth",
    label="Login Rate Limit (per min)",
    fenced=False,
)

# Allowlist of permitted email domains for signup/login/SSO/
# admin-create. Default [] means unrestricted. JSONB-backed key — no
# Alembic migration required.
ALLOWED_EMAIL_DOMAINS = PersistentConfig[list[str]](
    key="allowed_email_domains",
    type_=list[str],
    env_default_factory=lambda: settings.allowed_email_domains_list,
    tab="auth",
    label="Allowed Email Domains",
    fenced=False,
)

# When False, POST /auth/login returns 403 for users without
# manage_settings — admins always retain password-login as a break-glass
# escape hatch. Default True. JSONB-backed key — no Alembic migration
# required.
PASSWORD_LOGIN_ENABLED = PersistentConfig[bool](
    key="password_login_enabled",
    type_=bool,
    env_default_factory=lambda: settings.password_login_enabled,
    tab="auth",
    label="Password Login Enabled",
    fenced=False,
)

AI_ENABLED = PersistentConfig[bool](
    key="ai_enabled",
    type_=bool,
    env_default=True,
    tab="ai",
    label="AI Features Enabled",
    fenced=True,
)

# Uncached like the model settings, so a provider/model pair is read from the
# same committed rows.
LLM_PROVIDER = PersistentConfig[str](
    key="llm_provider",
    type_=str,
    env_default_factory=lambda: (
        "anthropic" if anthropic_configured() else "openai_compatible"
    ),
    tab="ai",
    label="LLM Provider",
    cache=False,
    fenced=False,
)


def llm_model_default(provider: str, *, light: bool = False) -> str:
    """The model ``provider`` uses when no admin override is set, or ``""``."""
    if provider == "anthropic":
        # Bedrock and Vertex don't serve Anthropic's model names, so they have
        # no default; Foundry deployments may carry them.
        chat = settings.llm_model or (
            ""
            if settings.anthropic_platform in ("bedrock", "vertex")
            else DEFAULT_LLM_MODEL
        )
        if not light:
            return chat
        if settings.llm_model_light:
            return settings.llm_model_light
        # Foundry deployments, Bedrock inference profiles and Vertex IDs don't
        # use Anthropic's model names, so reuse the model the operator set.
        if settings.anthropic_platform != "anthropic":
            return chat
        return "claude-haiku-5-5"
    if light:
        # Reuse OPENAI_MODEL rather than a hardcoded name, which 404s on Azure
        # OpenAI, gateways and Ollama, where it must match a real deployment.
        return settings.openai_model_light or settings.openai_model
    return settings.openai_model


_MODEL_RESET_LOCK_SQL = text(
    "LOCK TABLE catalog.app_settings IN SHARE ROW EXCLUSIVE MODE"
)


def _accepts_settings(resolver: Callable[..., object]) -> bool:
    """Whether an extension's resolver takes the prospective ``settings``."""
    params = inspect.signature(resolver).parameters.values()
    return any(p.name == "settings" or p.kind is p.VAR_KEYWORD for p in params)


async def prospective_settings(
    db: AsyncSession, changes: Mapping[str, object]
) -> dict[str, Any]:
    """Committed setting values with a batch's ``changes`` applied.

    A batch that clears a model override also holds off other settings writes
    until its transaction ends, so the default it resolves is the one committed.
    """
    if any(is_unset_model(key, value) for key, value in changes.items()):
        # A row lock can't stop the insert of a provider key that has no row.
        await db.execute(_MODEL_RESET_LOCK_SQL)
    return {**await _load_registry_values(db), **changes}


def provider_model_kwargs(
    cfg: PersistentConfig[Any], snapshot: Mapping[str, object]
) -> dict[str, Any]:
    """The ``settings=`` argument for a set/reset of ``cfg`` in a batch."""
    return {"settings": snapshot} if isinstance(cfg, _ProviderModelConfig) else {}


class _ProviderModelConfig(PersistentConfig[str]):
    """A model setting whose default follows the selected LLM provider.

    The stored default is empty, and a blank or whitespace value, including one
    an older version stored, means no override; either resolves to the selected
    provider's default on each read. Reads skip the shared cache: older releases
    read ``config:<key>`` as the model itself and only ever evict that key, so
    no cached copy stays coherent across a rolling deploy. Writes still evict
    that key for them.
    """

    def __init__(self, key: str, *, light: bool, label: str, fenced: bool) -> None:
        super().__init__(
            key,
            type_=str,
            env_default="",
            tab="ai",
            label=label,
            cache=False,
            fenced=fenced,
        )
        self.light = light

    async def default_for(
        self,
        db: AsyncSession,
        provider: str,
        runtime_config: dict[str, object] | None = None,
        settings: Mapping[str, object] | None = None,
    ) -> str:
        """The model ``provider`` uses when no admin override is set.

        A caller that already resolved the provider's runtime config passes it,
        so the model and endpoint come from one snapshot. ``settings`` resolves
        the provider against values not yet committed.

        An extension provider, or an overlay under a built-in name, supplies its
        own ``default_model`` through ``resolve_runtime_config``; without one
        it takes the community default.
        """
        from app.core.ai_credentials import OpenAICredentialDestinationError
        from app.platform.extensions import get_ai_provider
        from app.platform.extensions.defaults import (
            DefaultAnthropicProvider,
            DefaultOpenAICompatibleProvider,
        )

        try:
            ext = get_ai_provider(provider)
        except ValueError:
            return llm_model_default(provider, light=self.light)
        built_in_resolvers = (
            DefaultAnthropicProvider.resolve_runtime_config,
            DefaultOpenAICompatibleProvider.resolve_runtime_config,
        )
        if type(ext).resolve_runtime_config not in built_in_resolvers:
            # A stale endpoint must not stop the settings page or an import
            # that would repair it; the call-time check still rejects it.
            config = runtime_config
            if config is None:
                try:
                    config = (
                        await ext.resolve_runtime_config(db, settings=settings)
                        if settings is not None
                        and _accepts_settings(ext.resolve_runtime_config)
                        else await ext.resolve_runtime_config(db)
                    )
                except OpenAICredentialDestinationError:
                    config = {}
            model = config.get("default_model")
            if isinstance(model, str) and model.strip():
                return model
        default = llm_model_default(provider, light=self.light)
        if not default and self.light:
            # No platform default: follow the chat model an admin set.
            return await LLM_MODEL.for_provider(db, provider, runtime_config)
        return default

    async def resolved_default(
        self, db: AsyncSession, settings: Mapping[str, object] | None = None
    ) -> str:
        provider = (
            settings[LLM_PROVIDER.key]
            if settings is not None and LLM_PROVIDER.key in settings
            else await LLM_PROVIDER.get(db)
        )
        return await self.default_for(db, provider, settings=settings)

    async def override(self, db: AsyncSession) -> str:
        """The admin's model, or ``""`` when none is set."""
        value = await super().get_uncached(db)
        return value if value.strip() else ""

    async def get_uncached(self, db: AsyncSession) -> str:
        # get() lands here too, since this setting is uncached.
        return await self.override(db) or await self.resolved_default(db)

    async def for_provider(
        self,
        db: AsyncSession,
        provider: str,
        runtime_config: dict[str, object] | None = None,
    ) -> str:
        """The override, or ``provider``'s default, for a caller that has
        already chosen the provider, so a concurrent switch can't pair it with
        another provider's model."""
        return await self.override(db) or await self.default_for(
            db, provider, runtime_config
        )

    async def set(
        self,
        db: AsyncSession,
        value: str,
        *,
        user_id: uuid.UUID | None = None,
        ip_address: str | None = None,
        commit: bool = True,
        old_value: Any = _UNSET,
        settings: Mapping[str, object] | None = None,
    ) -> None:
        if not value.strip():
            await self.reset(
                db,
                user_id=user_id,
                ip_address=ip_address,
                commit=commit,
                old_value=old_value,
                settings=settings,
            )
            return
        await super().set(
            db,
            value,
            user_id=user_id,
            ip_address=ip_address,
            commit=commit,
            old_value=old_value,
        )


LLM_MODEL = _ProviderModelConfig(
    "llm_model", light=False, label="LLM Model", fenced=False
)


async def llm_model_unset(db: AsyncSession, provider: str) -> bool:
    """Whether ``provider`` has neither an admin model nor a default one."""
    if llm_model_default(provider):
        return False
    return not await LLM_MODEL.for_provider(db, provider)


OPENAI_BASE_URL = PersistentConfig[str](
    key="openai_base_url",
    type_=str,
    env_default_factory=lambda: settings.openai_base_url or "",
    tab="ai",
    label="OpenAI-Compatible Base URL",
    fenced=False,
)

EMBEDDING_MODEL = PersistentConfig[str](
    key="embedding_model",
    type_=str,
    env_default_factory=lambda: settings.embedding_model,
    tab="ai",
    label="Embedding Model",
    fenced=False,
)

EMBEDDING_DIMS = PersistentConfig[int](
    key="embedding_dims",
    type_=int,
    env_default_factory=lambda: settings.embedding_dims,
    tab="ai",
    label="Embedding Dimensions",
    fenced=False,
)

EMBEDDING_BASE_URL = PersistentConfig[str](
    key="embedding_base_url",
    type_=str,
    env_default_factory=lambda: settings.embedding_base_url or "",
    tab="ai",
    label="Embedding Base URL",
    fenced=False,
)

SEMANTIC_SEARCH_ENABLED = PersistentConfig[bool](
    key="semantic_search_enabled",
    type_=bool,
    env_default=False,
    tab="ai",
    label="Semantic Search",
    fenced=True,
)

AI_SEND_SAMPLE_VALUES = PersistentConfig[bool](
    key="ai_send_sample_values",
    type_=bool,
    env_default=True,
    tab="ai",
    label="Send Sample Values to LLM",
    fenced=False,
)

LLM_MODEL_LIGHT = _ProviderModelConfig(
    "llm_model_light",
    light=True,
    label="Light LLM Model (SQL/Metadata)",
    fenced=False,
)


def is_unset_model(key: str, value: object) -> bool:
    """Whether a stored model value is blank, which means the provider's default."""
    return (
        key in (LLM_MODEL.key, LLM_MODEL_LIGHT.key)
        and isinstance(value, str)
        and not value.strip()
    )


MAX_AI_TOKENS_PER_USER_PER_DAY = PersistentConfig[int](
    key="max_ai_tokens_per_user_per_day",
    type_=int,
    env_default=0,
    tab="ai",
    label="Max AI Tokens per User per Day (0=unlimited)",
    fenced=False,
)

GLOBAL_RATE_LIMIT = PersistentConfig[int](
    key="global_rate_limit",
    type_=int,
    env_default=_DEFAULT_GLOBAL_RATE_LIMIT,
    tab="network",
    label="Global Rate Limit (per second)",
    fenced=False,
)

SEMANTIC_SEARCH_RATE_LIMIT = PersistentConfig[int](
    key="semantic_search_rate_limit",
    type_=int,
    env_default=_DEFAULT_SEMANTIC_SEARCH_RATE_LIMIT,
    tab="network",
    label="Semantic Search Rate Limit (per minute)",
    fenced=False,
)

BASEMAP_PROXY_RATE_LIMIT = PersistentConfig[int](
    key="basemap_proxy_rate_limit",
    type_=int,
    env_default=_DEFAULT_BASEMAP_PROXY_RATE_LIMIT,
    tab="network",
    label="Basemap Proxy Rate Limit (per minute)",
    fenced=False,
)

CORS_ALLOWED_ORIGINS = PersistentConfig[str](
    key="cors_allowed_origins",
    type_=str,
    env_default_factory=lambda: settings.cors_allowed_origins,
    tab="network",
    label="CORS Allowed Origins",
    fenced=False,
)

OGC_ITEMS_MAX_PAGE_SIZE = PersistentConfig[int](
    key="ogc_items_max_page_size",
    type_=int,
    env_default=_DEFAULT_OGC_ITEMS_MAX_PAGE_SIZE,
    tab="network",
    label="OGC Features Max Page Size (items limit ceiling)",
    fenced=False,
)

UPLOAD_MAX_SIZE_MB = PersistentConfig[int](
    key="upload_max_size_mb",
    type_=int,
    env_default_factory=lambda: settings.upload_max_size_mb,
    tab="storage",
    label="Upload Max Size (MB)",
    fenced=False,
)

UPLOAD_ALLOWED_EXTENSIONS = PersistentConfig[str](
    key="upload_allowed_extensions",
    type_=str,
    env_default_factory=lambda: settings.upload_allowed_extensions,
    tab="storage",
    label="Allowed Upload Extensions",
    fenced=False,
)

MAX_STORAGE_BYTES_PER_USER = PersistentConfig[int](
    key="max_storage_bytes_per_user",
    type_=int,
    env_default=0,
    tab="storage",
    label="Max Storage per User (bytes, 0=unlimited)",
    fenced=False,
)

MAX_DATASETS_PER_USER = PersistentConfig[int](
    key="max_datasets_per_user",
    type_=int,
    env_default=0,
    tab="storage",
    label="Max Datasets per User (0=unlimited)",
    fenced=False,
)

# Checked at each story image upload; images already stored stay.
MAX_STORY_IMAGE_MB_PER_USER = PersistentConfig[int](
    key="max_story_image_mb_per_user",
    type_=int,
    env_default=0,
    tab="storage",
    label="Max Story Image Storage per User (MB, 0=unlimited)",
    fenced=False,
)

# Lowering it frees no storage until each dataset's next replacement or restore.
PREVIOUS_VERSIONS_KEPT = PersistentConfig[int](
    key="previous_versions_kept",
    type_=int,
    env_default=3,
    tab="storage",
    label="Previous Versions Kept per Dataset",
    fenced=False,
)


async def _load_registry_values(db: AsyncSession) -> dict[str, Any]:
    """Every registered key's override or env_default, model defaults unresolved."""
    settings_dict: dict[str, Any] = {cfg.key: cfg.env_default for cfg in _registry}

    if not _is_env_only():
        result = await db.execute(select(AppSetting))
        all_settings = {row.key: row.value for row in result.scalars().all()}
        for cfg in _registry:
            raw = all_settings.get(cfg.key)
            if raw is not None:
                # AppSetting.value is JSONB — unwrap the stored scalar wrapper
                unwrapped = (
                    raw if not isinstance(raw, dict) or "v" not in raw else raw["v"]
                )
                value, _ok = _validate_or_fallback(cfg, unwrapped)
                settings_dict[cfg.key] = value
    return settings_dict


async def get_allowed_extensions_list(db: AsyncSession) -> list[str]:
    """Return the allowed upload extensions as a parsed list."""
    raw = await UPLOAD_ALLOWED_EXTENSIONS.get(db)
    return [e.strip() for e in raw.split(",")]


# A direct lookup costs the same SQL round trip as checking the generation.
# It avoids waiting on Redis and sees zero even if the generation fails to advance.
TILE_CACHE_TTL = PersistentConfig[int](
    key="tile_cache_ttl",
    type_=int,
    env_default_factory=lambda: settings.tile_cache_ttl,
    tab="storage",
    label="Tile Cache TTL (s)",
    cache=False,
    fenced=True,
)

# Defined inline to avoid a circular import of the router constants.
_DEFAULT_BASEMAPS = [
    {
        "id": "openfreemap-positron",
        "label": "OpenFreeMap Positron",
        "url": "https://tiles.openfreemap.org/styles/positron",
        "enabled": True,
        "is_preset": True,
        "attribution": "&copy; <a href='https://openfreemap.org'>OpenFreeMap</a>, &copy; <a href='https://openmaptiles.org/'>OpenMapTiles</a>, &copy; <a href='https://www.openstreetmap.org/copyright'>OpenStreetMap</a> contributors",
    },
    {
        "id": "openfreemap-dark",
        "label": "OpenFreeMap Dark",
        "url": "https://tiles.openfreemap.org/styles/dark",
        "enabled": True,
        "is_preset": True,
        "attribution": "&copy; <a href='https://openfreemap.org'>OpenFreeMap</a>, &copy; <a href='https://openmaptiles.org/'>OpenMapTiles</a>, &copy; <a href='https://www.openstreetmap.org/copyright'>OpenStreetMap</a> contributors",
    },
    {
        "id": "openstreetmap",
        "label": "OpenStreetMap",
        "url": "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
        "enabled": True,
        "is_preset": True,
        "attribution": "&copy; <a href='https://www.openstreetmap.org/copyright'>OpenStreetMap</a> contributors",
    },
    {
        "id": "openfreemap-bright",
        "label": "OpenFreeMap Bright",
        "url": "https://tiles.openfreemap.org/styles/bright",
        "enabled": True,
        "is_preset": True,
        "attribution": "&copy; <a href='https://openfreemap.org'>OpenFreeMap</a>, &copy; <a href='https://openmaptiles.org/'>OpenMapTiles</a>, &copy; <a href='https://www.openstreetmap.org/copyright'>OpenStreetMap</a> contributors",
    },
]

_DEFAULT_MAP_DEFAULTS = {"center_lat": 20.0, "center_lng": 0.0, "zoom": 2.0}

BASEMAPS = PersistentConfig[list[dict[str, Any]]](
    key="basemaps",
    type_=list[dict[str, Any]],
    env_default=_DEFAULT_BASEMAPS,
    tab="map",
    label="Basemaps",
    fenced=False,
)

MAP_DEFAULTS = PersistentConfig[dict[str, float]](
    key="map_defaults",
    type_=dict[str, float],
    env_default=_DEFAULT_MAP_DEFAULTS,
    tab="map",
    label="Map Defaults",
    fenced=False,
)


ENABLED_PLUGINS = PersistentConfig[list[str] | None](
    key="enabled_plugins",
    type_=list[str] | None,
    env_default=None,
    tab="map",
    label="Enabled Plugins",
    fenced=False,
)

# Empty by default, which keeps story embed and video blocks off.
STORY_FRAME_HOSTS = PersistentConfig[list[dict[str, Any]]](
    key="story_frame_hosts",
    type_=list[dict[str, Any]],
    env_default_factory=list,
    tab="network",
    label="Story Embed and Video Hosts",
    fenced=False,
)


def _default_role_permissions() -> dict:
    from app.core.permissions import DEFAULT_ROLE_PERMISSIONS

    return DEFAULT_ROLE_PERMISSIONS


ROLE_PERMISSIONS = PersistentConfig[dict[str, dict[str, bool]]](
    key="role_permissions",
    type_=dict[str, dict[str, bool]],
    env_default_factory=_default_role_permissions,
    tab="permissions",
    label="Role Permissions",
    fenced=True,
)

BRANDING_SHOW_BADGE = PersistentConfig[bool](
    key="branding.show_badge",
    type_=bool,
    env_default=True,
    tab="branding",
    label="Show Powered by GeoLens Footer Label",
    fenced=False,
)


def get_cached_login_rate_limit() -> int:
    """Sync accessor for slowapi callable -- reads from sync cache, falls back to default."""
    cached = _sync_rate_limit_cache.get("login_rate_limit")
    if cached and (time.monotonic() - cached[1]) < _CACHE_TTL:
        return cached[0]
    return LOGIN_RATE_LIMIT.env_default


def get_cached_global_rate_limit() -> int:
    """Sync accessor for slowapi callable -- reads from sync cache, falls back to default."""
    cached = _sync_rate_limit_cache.get("global_rate_limit")
    if cached and (time.monotonic() - cached[1]) < _CACHE_TTL:
        return cached[0]
    return _DEFAULT_GLOBAL_RATE_LIMIT


def get_cached_semantic_search_rate_limit() -> int:
    """Sync accessor for slowapi callable -- reads from sync cache, falls back to default.

    Caps OpenAI embedding cost-DoS by limiting unique novel queries per IP.
    Default 30/min matches the audit recommendation for cost-sensitive endpoints.
    Configurable at runtime via the admin Settings UI / PUT /settings/ with key
    `semantic_search_rate_limit` (there is no SEMANTIC_SEARCH_RATE_LIMIT env var;
    Settings uses extra="ignore").
    """
    cached = _sync_rate_limit_cache.get("semantic_search_rate_limit")
    if cached and (time.monotonic() - cached[1]) < _CACHE_TTL:
        return cached[0]
    return _DEFAULT_SEMANTIC_SEARCH_RATE_LIMIT


def get_cached_basemap_proxy_rate_limit() -> int:
    """Sync accessor for slowapi callable -- reads from sync cache, falls back to default.

    Caps commercial-tier basemap key replay from anonymous clients.
    Default 120/min is loose enough for the SPA boot path (one call per page load
    across users behind a shared NAT) while still bounding attacker throughput.
    Configurable at runtime via the admin Settings UI / PUT /settings/ with key
    `basemap_proxy_rate_limit` (there is no BASEMAP_PROXY_RATE_LIMIT env var;
    Settings uses extra="ignore").
    """
    cached = _sync_rate_limit_cache.get("basemap_proxy_rate_limit")
    if cached and (time.monotonic() - cached[1]) < _CACHE_TTL:
        return cached[0]
    return _DEFAULT_BASEMAP_PROXY_RATE_LIMIT
