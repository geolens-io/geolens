"""Config export, import (merge/overwrite), dry-run, and connectivity validation."""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import time
import uuid
from collections import Counter
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import datetime, timezone
from typing import Any

import httpx
import structlog
from pydantic import ValidationError
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.platform.config_ops.exceptions import (
    ConfigApplyError,
    ConfigBusyError,
    ConfigLockedError,
    ConfigPreviewError,
    ConfigValidationError,
)

from app.core.config import settings as app_settings
from app.core.db.models import AppSetting
from app.modules.auth.oauth.schemas import (
    SAML_PROVIDER_FIELDS,
    OAuthProviderCreate,
    OAuthProviderUpdate,
)
from app.modules.auth.permissions import validate_permission_matrix
from app.platform.config_ops.schemas import (
    ConnectivityResult,
    DryRunResponse,
    ImportMode,
    ImportResult,
    OAuthProviderChange,
    ServiceProbeResult,
    SettingChange,
)
from app.modules.settings.schemas import SETTING_VALIDATORS

logger = structlog.stdlib.get_logger(__name__)

_EXPORT_VERSION = "1.0"
_PREVIEW_TOKEN_VERSION = 1
_PREVIEW_TOKEN_TTL_SECONDS = 10 * 60
_CONFIG_IMPORT_LOCK_SQL = text(
    "LOCK TABLE catalog.oauth_providers, catalog.app_settings IN EXCLUSIVE MODE"
)
_DIGEST_DOMAIN_PREFIX = b"geolens.config-preview.v1\0"


def _provider_to_dict(provider: Any) -> dict:
    """Convert an OAuthProvider ORM object to a dict, omitting encrypted secret."""
    return {
        "slug": provider.slug,
        "display_name": provider.display_name,
        "provider_type": provider.provider_type,
        "client_id": provider.client_id,
        "discovery_url": provider.discovery_url,
        "authorize_url": provider.authorize_url,
        "token_url": provider.token_url,
        "userinfo_url": provider.userinfo_url,
        "idp_entity_id": provider.__dict__.get("idp_entity_id"),
        "idp_sso_url": provider.__dict__.get("idp_sso_url"),
        "sp_entity_id": provider.__dict__.get("sp_entity_id"),
        "scopes": provider.scopes,
        "default_role": provider.default_role,
        "group_claim": provider.group_claim,
        "group_role_mapping": provider.group_role_mapping,
        "enabled": provider.enabled,
    }


_PROVIDER_COMPARE_FIELDS = [
    "display_name",
    "provider_type",
    "client_id",
    "discovery_url",
    "authorize_url",
    "token_url",
    "userinfo_url",
    "idp_entity_id",
    "idp_sso_url",
    "sp_entity_id",
    "scopes",
    "default_role",
    "group_claim",
    "group_role_mapping",
    "enabled",
]

_OAUTH_ENDPOINT_FIELDS = frozenset(
    {"discovery_url", "authorize_url", "token_url", "userinfo_url"}
)


def _diff_provider(existing_dict: dict, imported: dict) -> list[str]:
    changed = []
    for field in _PROVIDER_COMPARE_FIELDS:
        if field in imported and imported[field] != existing_dict.get(field):
            changed.append(field)
    # Write-only credentials can't be compared to their encrypted stored
    # values; presence alone means apply will rotate one. Field names only —
    # never expose either secret value.
    for field in ("client_secret", "idp_certificate"):
        if imported.get(field):
            changed.append(field)
    return changed


async def export_config(db: AsyncSession) -> dict:
    """Export all PersistentConfig settings and OAuth providers as a dict.

    OAuth provider secrets are redacted (client_secret_encrypted omitted).
    """
    from app.core.persistent_config import (
        LLM_MODEL,
        LLM_MODEL_LIGHT,
        LLM_PROVIDER,
        _registry,
    )
    from app.modules.auth.oauth import service as oauth_service

    settings_dict: dict[str, Any] = {}
    for cfg in _registry:
        if cfg in (LLM_MODEL, LLM_MODEL_LIGHT):
            # Registry order exports the provider first; models follow it.
            provider = settings_dict[LLM_PROVIDER.key]
            settings_dict[cfg.key] = await cfg.for_provider(db, provider)
        else:
            settings_dict[cfg.key] = await cfg.get(db)

    providers = await oauth_service.list_providers(db, include_saml_fields=True)
    providers_list = [_provider_to_dict(p) for p in providers]

    export = {
        "version": _EXPORT_VERSION,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "settings": settings_dict,
        "oauth_providers": providers_list,
    }

    logger.info(
        "config_exported",
        settings_count=len(settings_dict),
        providers_count=len(providers_list),
    )
    return export


@dataclass(frozen=True)
class ConfigImportPlan:
    """Validated, normalized import plan shared by preview and apply."""

    validated_settings: dict[str, Any]
    settings_to_apply: dict[str, Any]
    normalized_providers: list[dict[str, Any]]
    providers_to_apply: list[dict[str, Any]]
    setting_changes: list[dict[str, Any]]
    provider_changes: list[dict[str, Any]]
    skipped_unknown: list[str]
    skipped_restricted: list[str]
    oauth_accounts_deleted: int
    payload_digest: str
    state_digest: str
    caller_is_enterprise: bool
    prospective_settings: dict[str, Any] = dataclass_field(default_factory=dict)


async def acquire_config_import_lock(db: AsyncSession) -> None:
    """Freeze settings and OAuth writes for preflight-through-commit.

    PostgreSQL's ``EXCLUSIVE`` lock still permits reads but conflicts with DML
    and ``SELECT .. FOR UPDATE``, so every writer is covered without opting in.
    OAuth listed first to match the lock order of the password-login/SSO
    lockout guards (provider rows before ``app_settings``) to avoid deadlock.
    """
    await db.execute(_CONFIG_IMPORT_LOCK_SQL)


def _preview_signing_key() -> bytes:
    return app_settings.jwt_secret_key.get_secret_value().encode("utf-8")


def _domain_hmac(domain: str, value: bytes) -> bytes:
    """Authenticate preview material in a purpose-specific namespace."""
    domain_bytes = domain.encode("ascii")
    return hmac.new(
        _preview_signing_key(),
        _DIGEST_DOMAIN_PREFIX + domain_bytes + b"\0" + value,
        hashlib.sha256,
    ).digest()


def _canonical_digest(value: Any, *, domain: str) -> str:
    """Return a keyed canonical digest for one preview-token purpose."""
    encoded = json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        default=str,
    ).encode("utf-8")
    return _domain_hmac(domain, encoded).hex()


def _urlsafe_encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _urlsafe_decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)


def _credential_version(value: str | None) -> str | None:
    """Return a non-reversible version marker for a stored credential."""
    if value is None:
        return None
    return _domain_hmac("credential-version", value.encode("utf-8")).hex()


def _oauth_account_state(account: Any) -> dict[str, Any]:
    """Project linked-account identity/version state without exposing subjects."""
    return {
        "id": str(account.id),
        "provider_id": str(account.provider_id),
        "user_id": str(account.user_id),
        "created_at": account.created_at,
        "subject_version": _domain_hmac(
            "oauth-account-subject", account.subject.encode("utf-8")
        ).hex(),
    }


def _provider_state_dict(provider: Any) -> dict[str, Any]:
    """Project all provider state relevant to destructive overwrite approval.

    Unlike the export projection, binds provider identity and write-only
    credential versions — never the credential material itself.
    """
    return {
        "id": str(provider.id),
        "updated_at": provider.updated_at,
        "config": _provider_to_dict(provider),
        "client_secret_version": _credential_version(provider.client_secret_encrypted),
        "idp_certificate_version": _credential_version(
            provider.__dict__.get("idp_certificate")
        ),
    }


def _issue_preview_token(plan: ConfigImportPlan, mode: ImportMode) -> str:
    claims = {
        "v": _PREVIEW_TOKEN_VERSION,
        "mode": mode,
        "payload": plan.payload_digest,
        "state": plan.state_digest,
        "exp": int(time.time()) + _PREVIEW_TOKEN_TTL_SECONDS,
    }
    payload = json.dumps(claims, sort_keys=True, separators=(",", ":")).encode("utf-8")
    signature = _domain_hmac("token-signature", payload)
    return f"{_urlsafe_encode(payload)}.{_urlsafe_encode(signature)}"


def _requires_preview(plan: ConfigImportPlan, mode: ImportMode) -> bool:
    """Overwrite, and any import that would delete every stored embedding."""
    return mode == "overwrite" or any(
        change.get("reason_code") == "embedding_width_changed"
        for change in plan.setting_changes
    )


def _verify_preview_token(
    token: str | None, plan: ConfigImportPlan, mode: ImportMode
) -> None:
    message = (
        "A current matching dry-run is required before applying this import; "
        "preview the configuration again and retry."
    )
    if not token:
        raise ConfigPreviewError(message)
    try:
        payload_part, signature_part = token.split(".", 1)
        payload = _urlsafe_decode(payload_part)
        supplied_signature = _urlsafe_decode(signature_part)
        expected_signature = _domain_hmac("token-signature", payload)
        if not hmac.compare_digest(supplied_signature, expected_signature):
            raise ValueError("invalid signature")
        claims = json.loads(payload)
        if not isinstance(claims, dict):
            raise ValueError("invalid claims")
        if (
            claims.get("v") != _PREVIEW_TOKEN_VERSION
            or claims.get("mode") != mode
            or claims.get("payload") != plan.payload_digest
            or claims.get("state") != plan.state_digest
            or not isinstance(claims.get("exp"), int)
            or claims["exp"] <= int(time.time())
        ):
            raise ValueError("stale preview")
    except (ValueError, TypeError, KeyError, binascii.Error, UnicodeError) as exc:
        raise ConfigPreviewError(message) from exc


def _safe_setting_validation_message(key: str, exc: Exception) -> str:
    """Return a useful validation error without reflecting submitted values."""
    from app.core.ai_credentials import OpenAICredentialDestinationError

    if isinstance(exc, OpenAICredentialDestinationError):
        # Code-owned policy text only; never interpolates the submitted
        # endpoint or credential.
        return f"Validation failed for setting '{key}': {exc}"
    if key == "role_permissions":
        message = str(exc)
        if "manage_tenants" in message:
            return (
                "Validation failed for setting 'role_permissions': "
                "manage_tenants cannot be granted by stored roles."
            )
        return (
            "Validation failed for setting 'role_permissions': "
            "the permission matrix violates a lockout or escalation invariant."
        )
    return f"Validation failed for setting '{key}': invalid value."


def _safe_pydantic_provider_message(
    index: int,
    exc: ValidationError,
) -> str:
    """Summarize schema failures using only code-owned field names."""
    allowed_fields = set(OAuthProviderCreate.model_fields) | set(
        OAuthProviderUpdate.model_fields
    )
    fields: set[str] = set()
    for error in exc.errors(
        include_url=False,
        include_context=False,
        include_input=False,
    ):
        location = error.get("loc") or ()
        if location and isinstance(location[0], str) and location[0] in allowed_fields:
            fields.add(location[0])
    suffix = f" Fields: {', '.join(sorted(fields))}." if fields else ""
    return f"OAuth provider at index {index} failed schema validation.{suffix}"


def _validate_setting_value(key: str, value: Any, cfg: Any) -> Any:
    validator = SETTING_VALIDATORS.get(key)
    if validator is not None:
        try:
            value = validator(value)
        except (ValueError, TypeError) as exc:
            raise ConfigValidationError(
                _safe_setting_validation_message(key, exc)
            ) from exc

    try:
        validated_value = cfg._adapter.validate_python(value)
    except ValidationError as exc:
        raise ConfigValidationError(_safe_setting_validation_message(key, exc)) from exc

    # Must inspect the canonical value: a raw JSON string like "false" passes
    # a truthiness check but canonicalizes to False, producing a lockout matrix.
    if key == "role_permissions":
        try:
            validate_permission_matrix(validated_value)
        except (ValueError, TypeError) as exc:
            raise ConfigValidationError(
                _safe_setting_validation_message(key, exc)
            ) from exc
    return validated_value


def _validate_login_method_plan(
    *,
    password_login_enabled: bool,
    existing_providers: list[Any],
    normalized_providers: list[dict[str, Any]],
    mode: ImportMode,
    hidden_slugs: frozenset[str] = frozenset(),
) -> None:
    """Refuse a plan that leaves no way to sign in.

    ``hidden_slugs`` names stored providers the sign-in page does not offer;
    they stay in the plan but are no way in.
    """
    if password_login_enabled:
        return

    if mode == "overwrite":
        enabled_provider_count = sum(
            bool(provider.get("enabled", True)) for provider in normalized_providers
        )
    else:
        final_enabled = {
            provider.slug: bool(provider.enabled) for provider in existing_providers
        }
        for provider in normalized_providers:
            slug = provider["slug"]
            if slug in final_enabled:
                final_enabled[slug] = bool(provider.get("enabled", final_enabled[slug]))
            else:
                final_enabled[slug] = bool(provider.get("enabled", True))
        enabled_provider_count = sum(
            enabled
            for slug, enabled in final_enabled.items()
            if slug not in hidden_slugs
        )

    if enabled_provider_count == 0:
        raise ConfigValidationError(
            "Configuration import would disable every login method; enable "
            "password login or at least one SSO provider."
        )


def _without_unset_saml_fields(provider: dict[str, Any]) -> dict[str, Any]:
    """Drop SAML keys that are null: an export and the stored dry-run payload
    carry them for an OIDC provider, and a present key trips the Community SAML gate."""
    return {
        key: value
        for key, value in provider.items()
        if key not in SAML_PROVIDER_FIELDS or value is not None
    }


def _normalize_provider_payload(
    raw_providers: list[Any],
    existing_by_slug: dict[str, Any],
    mode: ImportMode,
    dependent_account_counts: dict[uuid.UUID, int] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    from app.modules.auth.oauth import service as oauth_service

    normalized: list[dict[str, Any]] = []
    changes: list[dict[str, Any]] = []
    seen_slugs: set[str] = set()
    account_counts = dependent_account_counts or {}

    for index, raw in enumerate(raw_providers):
        if not isinstance(raw, dict):
            raise ConfigValidationError(
                f"OAuth provider at index {index} must be an object"
            )
        slug = raw.get("slug")
        if not isinstance(slug, str) or not slug:
            raise ConfigValidationError(
                f"OAuth provider at index {index} requires a slug"
            )
        if slug in seen_slugs:
            raise ConfigValidationError(
                f"OAuth provider at index {index} has a duplicate slug."
            )
        seen_slugs.add(slug)
        existing = existing_by_slug.get(slug)

        try:
            if mode == "overwrite" or existing is None:
                provider = OAuthProviderCreate.model_validate(
                    _without_unset_saml_fields(raw)
                )
                normalized_provider = oauth_service.normalize_provider_create(provider)
            else:
                update_fields = {
                    key: value
                    for key, value in raw.items()
                    if key != "slug"
                    and (value is not None or key in _OAUTH_ENDPOINT_FIELDS)
                }
                provider_update = OAuthProviderUpdate.model_validate(update_fields)
                normalized_provider = {
                    "slug": slug,
                    **oauth_service.normalize_provider_update(
                        existing, provider_update
                    ),
                }
        except ValidationError as exc:
            raise ConfigValidationError(
                _safe_pydantic_provider_message(index, exc)
            ) from exc
        except oauth_service.OAuthProviderConfigurationError as exc:
            raise ConfigValidationError(
                f"OAuth provider at index {index} failed security validation: {exc}"
            ) from exc
        except (ValueError, TypeError) as exc:
            raise ConfigValidationError(
                f"OAuth provider at index {index} has invalid configuration."
            ) from exc

        normalized.append(normalized_provider)
        if mode == "overwrite":
            action = "replace" if existing is not None else "create"
            changes.append(
                OAuthProviderChange(
                    slug=slug,
                    action=action,
                    dependent_accounts_deleted=(
                        account_counts.get(existing.id, 0)
                        if existing is not None
                        else 0
                    ),
                ).model_dump()
            )
        elif existing is None:
            changes.append(OAuthProviderChange(slug=slug, action="create").model_dump())
        else:
            changed = _diff_provider(_provider_to_dict(existing), normalized_provider)
            changes.append(
                OAuthProviderChange(
                    slug=slug,
                    action="update" if changed else "no_change",
                    changed_fields=changed or None,
                ).model_dump()
            )

    if mode == "overwrite":
        for slug in sorted(existing_by_slug):
            if slug not in seen_slugs:
                changes.append(
                    OAuthProviderChange(
                        slug=slug,
                        action="delete",
                        dependent_accounts_deleted=account_counts.get(
                            existing_by_slug[slug].id, 0
                        ),
                    ).model_dump()
                )

    return normalized, changes


def _providers_to_apply(
    normalized_providers: list[dict[str, Any]],
    provider_changes: list[dict[str, Any]],
    mode: ImportMode,
) -> list[dict[str, Any]]:
    """Filter true merge no-ops while preserving destructive overwrite input."""
    if mode == "overwrite":
        return normalized_providers
    return [
        provider
        for provider, change in zip(
            normalized_providers,
            provider_changes,
            strict=True,
        )
        if change["action"] in {"create", "update"}
    ]


def _validate_setting_payload(
    raw_settings: dict[str, Any],
    registry_map: dict[str, Any],
    *,
    caller_is_enterprise: bool,
    enterprise_only_tabs: set[str] | frozenset[str],
) -> tuple[dict[str, Any], dict[str, Any], list[str], list[str]]:
    """Validate writable values without reflecting inputs or reading the DB."""
    validated: dict[str, Any] = {}
    normalized: dict[str, Any] = {}
    skipped_unknown: list[str] = []
    skipped_restricted: list[str] = []
    for key, raw_value in raw_settings.items():
        cfg = registry_map.get(key)
        if cfg is None:
            skipped_unknown.append(key)
            normalized[key] = raw_value
            continue
        if not caller_is_enterprise and cfg.tab in enterprise_only_tabs:
            skipped_restricted.append(key)
            normalized[key] = raw_value
            continue
        value = _validate_setting_value(key, raw_value, cfg)
        validated[key] = value
        normalized[key] = value
    return validated, normalized, skipped_unknown, skipped_restricted


async def _load_setting_state(
    db: AsyncSession,
    registry: list[Any],
) -> tuple[dict[str, Any], set[str], set[str]]:
    """Load effective values plus source and stored-validity markers."""
    from app.core.persistent_config import (
        LLM_MODEL,
        LLM_MODEL_LIGHT,
        LLM_PROVIDER,
        _validate_or_fallback,
        is_unset_model,
    )

    result = await db.execute(select(AppSetting.key, AppSetting.value))
    stored_settings = {
        key: value
        for key, value in result.all()
        if not is_unset_model(
            key, value["v"] if isinstance(value, dict) and "v" in value else value
        )
    }
    overridden_keys = set(stored_settings)
    current_settings: dict[str, Any] = {}
    valid_stored_keys: set[str] = set()

    async def default_of(cfg: Any) -> Any:
        # Registry order loads the provider first; models follow this read.
        if cfg in (LLM_MODEL, LLM_MODEL_LIGHT) and LLM_PROVIDER.key in current_settings:
            return await cfg.default_for(db, current_settings[LLM_PROVIDER.key])
        return await cfg.resolved_default(db)

    for cfg in registry:
        if cfg.key not in stored_settings:
            current_settings[cfg.key] = await default_of(cfg)
            continue
        raw_value = stored_settings[cfg.key]
        unwrapped = (
            raw_value
            if not isinstance(raw_value, dict) or "v" not in raw_value
            else raw_value["v"]
        )
        current_value, stored_value_is_valid = _validate_or_fallback(cfg, unwrapped)
        if not stored_value_is_valid:
            current_value = await default_of(cfg)
        current_settings[cfg.key] = current_value
        if stored_value_is_valid:
            valid_stored_keys.add(cfg.key)
    return current_settings, overridden_keys, valid_stored_keys


_REASONS = {
    "unknown_setting": "Unknown setting key; retained for forward compatibility.",
    "restricted_setting": "Setting is not writable in the current runtime.",
    "pins_runtime_default": "Pins the current runtime default as a database override.",
    "repairs_invalid_override": "Repairs an invalid database override.",
    "omitted_reset_to_default": (
        "Omitted from overwrite payload; reset to runtime default."
    ),
    "embedding_model_changed": (
        "Changes the embedding model: stored embeddings from the previous "
        "model need regenerating."
    ),
    "embedding_width_changed": (
        "Changes the embedding column width: every stored embedding is deleted "
        "and must be regenerated."
    ),
}


def _reason(code: str | None) -> dict[str, str]:
    """The ``reason`` and ``reason_code`` fields of a setting change."""
    if code is None:
        return {}
    return {"reason": _REASONS[code], "reason_code": code}


def _overwrite_reset_code(key: str, current: Any, imported: Any) -> str:
    if key == "embedding_model" and current != imported:
        return "embedding_model_changed"
    return "omitted_reset_to_default"


def _build_setting_changes(
    raw_settings: dict[str, Any],
    registry_map: dict[str, Any],
    validated_settings: dict[str, Any],
    current_settings: dict[str, Any],
    overridden_keys: set[str],
    valid_stored_keys: set[str],
    blank_model_defaults: dict[str, str],
    *,
    caller_is_enterprise: bool,
    enterprise_only_tabs: set[str] | frozenset[str],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Create source-aware setting diffs and the exact write subset.

    ``blank_model_defaults`` maps each blank model key to the provider default
    it resets to; writing the blank removes the override.
    """
    settings_to_apply: dict[str, Any] = {}
    changes: list[dict[str, Any]] = []
    for key, raw_value in raw_settings.items():
        cfg = registry_map.get(key)
        if cfg is None:
            changes.append(
                SettingChange(
                    key=key,
                    current=None,
                    imported=raw_value,
                    action="skip_unknown",
                    **_reason("unknown_setting"),
                ).model_dump()
            )
            continue
        if not caller_is_enterprise and cfg.tab in enterprise_only_tabs:
            changes.append(
                SettingChange(
                    key=key,
                    current=current_settings[key],
                    imported=raw_value,
                    action="skip_restricted",
                    **_reason("restricted_setting"),
                ).model_dump()
            )
            continue

        value = validated_settings[key]
        current = current_settings[key]
        if key in blank_model_defaults:
            resets = key in overridden_keys
            if resets:
                settings_to_apply[key] = value
            changes.append(
                SettingChange(
                    key=key,
                    current=current,
                    imported=blank_model_defaults[key],
                    action="reset" if resets else "no_change",
                ).model_dump()
            )
            continue
        pins_runtime_default = key not in overridden_keys and current == value
        repairs_invalid_override = (
            key in overridden_keys and key not in valid_stored_keys
        )
        needs_write = (
            current != value or pins_runtime_default or repairs_invalid_override
        )
        if needs_write:
            settings_to_apply[key] = value
        reason_code = None
        if pins_runtime_default:
            reason_code = "pins_runtime_default"
        elif repairs_invalid_override:
            reason_code = "repairs_invalid_override"
        if current != value and key == "embedding_model":
            reason_code = "embedding_model_changed"
        changes.append(
            SettingChange(
                key=key,
                current=current,
                imported=value,
                action="update" if needs_write else "no_change",
                **_reason(reason_code),
            ).model_dump()
        )
    return settings_to_apply, changes


async def _load_oauth_account_rows(
    db: AsyncSession,
    mode: ImportMode,
    *,
    lock_rows: bool,
) -> list[Any]:
    """Load overwrite-dependent account state, optionally share-locking rows."""
    if mode != "overwrite":
        return []

    from app.modules.auth.oauth.models import OAuthAccount

    query = select(
        OAuthAccount.id,
        OAuthAccount.provider_id,
        OAuthAccount.user_id,
        OAuthAccount.subject,
        OAuthAccount.created_at,
    ).order_by(OAuthAccount.id)
    if lock_rows:
        # Import already holds EXCLUSIVE on oauth_providers; share-lock link
        # rows against update/delete (FK-backed inserts need a parent
        # key-share lock and can't pass the provider fence).
        query = query.with_for_update(read=True)
    result = await db.execute(query)
    return list(result.all())


def _flag_embedding_width_deletion(
    live: int | None,
    setting_changes: list[dict[str, Any]],
    validated_settings: dict[str, Any],
    mode: ImportMode,
    registry_map: dict[str, Any],
) -> None:
    """Warn when applying the import resizes the live embedding column.

    The apply step reconciles against the column's real width, which can differ
    from the saved setting, so the comparison uses storage and not the diff.
    """
    cfg = registry_map["embedding_dims"]
    if cfg.key in validated_settings:
        effective = validated_settings[cfg.key]
    elif mode == "overwrite":
        effective = cfg.env_default
    else:
        return
    if live is None or int(effective) == live:
        return
    for change in setting_changes:
        if change["key"] == cfg.key:
            change.update(_reason("embedding_width_changed"))
            # The apply reconciles the column even when the stored value
            # already matches, so the change is something to apply.
            if change["action"] == "no_change":
                change["action"] = "update"


async def preflight_import(
    db: AsyncSession,
    data: dict[str, Any],
    mode: ImportMode,
    *,
    lock_dependent_accounts: bool = False,
) -> ConfigImportPlan:
    """Build the exact validated plan used by both dry-run and import."""
    from app.core.edition import is_enterprise
    from app.core.persistent_config import (
        ENTERPRISE_ONLY_TABS,
        LLM_MODEL,
        LLM_MODEL_LIGHT,
        LLM_PROVIDER,
        _registry,
        is_unset_model,
    )
    from app.core.public_urls import _is_env_only
    from app.modules.auth.oauth import service as oauth_service
    from app.modules.auth.oauth.sign_in_methods import offered_at_sign_in

    if _is_env_only():
        raise ConfigLockedError("Configuration locked to environment variables")
    if mode not in ("merge", "overwrite"):
        raise ConfigValidationError(f"Unsupported import mode '{mode}'")

    raw_settings = data.get("settings")
    raw_providers = data.get("oauth_providers")
    if raw_settings is None:
        raw_settings = {}
    if raw_providers is None:
        raw_providers = []
    if not isinstance(raw_settings, dict):
        raise ConfigValidationError("settings must be an object")
    if not isinstance(raw_providers, list):
        raise ConfigValidationError("oauth_providers must be an array")

    caller_is_enterprise = is_enterprise()
    registry_map = {cfg.key: cfg for cfg in _registry}

    # Validate every recognized, writable input before touching database state,
    # so a malformed secret-bearing payload always takes the sanitized
    # validation path, even with a failed or mocked database connection.
    (
        validated_settings,
        normalized_payload_settings,
        skipped_unknown,
        skipped_restricted,
    ) = _validate_setting_payload(
        raw_settings,
        registry_map,
        caller_is_enterprise=caller_is_enterprise,
        enterprise_only_tabs=ENTERPRISE_ONLY_TABS,
    )
    current_settings, overridden_keys, valid_stored_keys = await _load_setting_state(
        db,
        _registry,
    )
    # Model defaults follow the provider this import leaves in place.
    final_provider = validated_settings.get(
        "llm_provider",
        LLM_PROVIDER.env_default
        if mode == "overwrite"
        else current_settings["llm_provider"],
    )
    # Overlay providers resolve their endpoint from settings, so the defaults
    # must see the endpoint this import writes, not the committed one.
    prospective_settings = dict(current_settings)
    if mode == "overwrite":
        prospective_settings.update(
            {
                cfg.key: cfg.env_default
                for cfg in _registry
                if cfg.key not in raw_settings
                and (caller_is_enterprise or cfg.tab not in ENTERPRISE_ONLY_TABS)
            }
        )
    prospective_settings.update(validated_settings)
    model_defaults = {
        cfg.key: await cfg.default_for(
            db, final_provider, settings=prospective_settings
        )
        for cfg in (LLM_MODEL, LLM_MODEL_LIGHT)
    }
    blank_model_defaults = {
        key: default
        for key, default in model_defaults.items()
        if is_unset_model(key, validated_settings.get(key))
    }
    settings_to_apply, setting_changes = _build_setting_changes(
        raw_settings,
        registry_map,
        validated_settings,
        current_settings,
        overridden_keys,
        valid_stored_keys,
        blank_model_defaults,
        caller_is_enterprise=caller_is_enterprise,
        enterprise_only_tabs=ENTERPRISE_ONLY_TABS,
    )

    if mode == "overwrite":
        for cfg in _registry:
            if cfg.key in raw_settings:
                continue
            if not caller_is_enterprise and cfg.tab in ENTERPRISE_ONLY_TABS:
                continue
            imported = cfg.env_default
            if cfg.key in model_defaults:
                imported = model_defaults[cfg.key]
            reason_code = _overwrite_reset_code(
                cfg.key, current_settings[cfg.key], imported
            )
            setting_changes.append(
                SettingChange(
                    key=cfg.key,
                    current=current_settings[cfg.key],
                    imported=imported,
                    action="reset",
                    **_reason(reason_code),
                ).model_dump()
            )

    from app.processing.embeddings.service import live_embedding_column_width

    live_column_width = await live_embedding_column_width(db)
    _flag_embedding_width_deletion(
        live_column_width, setting_changes, validated_settings, mode, registry_map
    )

    existing_providers = await oauth_service.list_providers(
        db, include_saml_fields=True
    )
    existing_by_slug = {provider.slug: provider for provider in existing_providers}

    account_rows = await _load_oauth_account_rows(
        db,
        mode,
        lock_rows=lock_dependent_accounts,
    )
    account_counts = Counter(account.provider_id for account in account_rows)

    normalized_providers, provider_changes = _normalize_provider_payload(
        raw_providers,
        existing_by_slug,
        mode,
        dict(account_counts),
    )
    providers_to_apply = _providers_to_apply(
        normalized_providers,
        provider_changes,
        mode,
    )

    if "password_login_enabled" in validated_settings:
        final_password_login_enabled = bool(
            validated_settings["password_login_enabled"]
        )
    elif mode == "overwrite":
        final_password_login_enabled = bool(
            registry_map["password_login_enabled"].env_default
        )
    else:
        final_password_login_enabled = bool(current_settings["password_login_enabled"])
    # Every enabled provider in the import passed validation and is offered, so
    # only stored providers the import leaves alone can be hidden.
    imported_slugs = {provider["slug"] for provider in normalized_providers}
    _validate_login_method_plan(
        password_login_enabled=final_password_login_enabled,
        existing_providers=existing_providers,
        hidden_slugs=frozenset(
            provider.slug
            for provider in existing_providers
            if provider.slug not in imported_slugs and not offered_at_sign_in(provider)
        ),
        normalized_providers=normalized_providers,
        mode=mode,
    )

    payload_digest = _canonical_digest(
        {
            "mode": mode,
            "settings": normalized_payload_settings,
            "oauth_providers": normalized_providers,
        },
        domain="payload",
    )
    state_digest = _canonical_digest(
        {
            "enterprise": caller_is_enterprise,
            "embedding_column_width": live_column_width,
            "settings": [
                {
                    "key": cfg.key,
                    "value": current_settings[cfg.key],
                    "overridden": cfg.key in overridden_keys,
                }
                for cfg in _registry
                if caller_is_enterprise or cfg.tab not in ENTERPRISE_ONLY_TABS
            ],
            "oauth_providers": sorted(
                (_provider_state_dict(provider) for provider in existing_providers),
                key=lambda provider: provider["config"]["slug"],
            ),
            "oauth_accounts": sorted(
                (_oauth_account_state(account) for account in account_rows),
                key=lambda account: account["id"],
            ),
        },
        domain="state",
    )

    return ConfigImportPlan(
        validated_settings=validated_settings,
        settings_to_apply=settings_to_apply,
        normalized_providers=normalized_providers,
        providers_to_apply=providers_to_apply,
        setting_changes=setting_changes,
        provider_changes=provider_changes,
        skipped_unknown=skipped_unknown,
        skipped_restricted=skipped_restricted,
        oauth_accounts_deleted=len(account_rows) if mode == "overwrite" else 0,
        payload_digest=payload_digest,
        state_digest=state_digest,
        caller_is_enterprise=caller_is_enterprise,
        prospective_settings=prospective_settings,
    )


async def dry_run_import(
    db: AsyncSession,
    data: dict,
    mode: ImportMode,
) -> DryRunResponse:
    """Validate and compare imported config without modifying the database."""
    plan = await preflight_import(db, data, mode)
    return DryRunResponse(
        settings={
            "changes": plan.setting_changes,
            "skipped_unknown": plan.skipped_unknown,
            "skipped_restricted": plan.skipped_restricted,
        },
        oauth_providers={
            "changes": plan.provider_changes,
            "dependent_accounts_deleted": plan.oauth_accounts_deleted,
        },
        preview_token=(
            _issue_preview_token(plan, mode) if _requires_preview(plan, mode) else None
        ),
    )


def _sanitized_provider_apply_error(
    index: int,
    exc: Exception,
) -> ConfigValidationError:
    """Map provider apply failures to non-reflective validation details."""
    from app.modules.auth.oauth import service as oauth_service

    if isinstance(exc, ValidationError):
        return ConfigValidationError(_safe_pydantic_provider_message(index, exc))
    if isinstance(exc, oauth_service.OAuthProviderConfigurationError):
        return ConfigValidationError(
            f"OAuth provider at index {index} failed security validation: {exc}"
        )
    return ConfigValidationError(
        f"OAuth provider at index {index} has invalid configuration."
    )


async def _create_imported_provider(
    db: AsyncSession,
    provider: dict[str, Any],
    index: int,
    *,
    overwrite: bool,
) -> None:
    from app.modules.auth.oauth import service as oauth_service

    if provider.get("provider_type") != "saml" and not provider.get("client_secret"):
        suffix = " in overwrite mode" if overwrite else ""
        raise ConfigValidationError(
            f"OAuth provider at index {index} requires client_secret{suffix}."
        )
    try:
        data = OAuthProviderCreate(**_without_unset_saml_fields(provider))
        await oauth_service.create_provider(db, data)
    except (ValidationError, ValueError, TypeError) as exc:
        raise _sanitized_provider_apply_error(index, exc) from exc


async def _update_imported_provider(
    db: AsyncSession,
    existing: Any,
    provider: dict[str, Any],
    index: int,
) -> bool:
    from app.modules.auth.oauth import service as oauth_service

    # Exported endpoint nulls explicitly clear the inactive OAuth mode; other
    # nulls keep merge mode's "leave unchanged" semantics.
    update_fields = {
        key: value
        for key, value in provider.items()
        if key != "slug" and (value is not None or key in _OAUTH_ENDPOINT_FIELDS)
    }
    if not update_fields:
        return False
    try:
        data = OAuthProviderUpdate(**update_fields)
        await oauth_service.update_provider(db, existing, data)
    except (ValidationError, ValueError, TypeError) as exc:
        raise _sanitized_provider_apply_error(index, exc) from exc
    return True


async def _apply_oauth_providers(
    db: AsyncSession,
    import_providers: list[dict],
    mode: ImportMode,
) -> tuple[int, int, int, int]:
    """Apply providers; return provider and cascaded-account deletion counts."""
    from app.modules.auth.oauth import service as oauth_service
    from app.modules.auth.oauth.models import OAuthAccount

    created = updated = deleted = accounts_deleted = 0

    if mode == "overwrite":
        account_count = await db.scalar(select(func.count()).select_from(OAuthAccount))
        # Treat a non-integer test double/fallback as zero rather than let
        # ``int(AsyncMock())`` invent a deletion count.
        accounts_deleted = account_count if isinstance(account_count, int) else 0
        existing = await oauth_service.list_providers(db)
        for provider in existing:
            await oauth_service.delete_provider(db, provider)
            deleted += 1
        await db.flush()

        for index, imp in enumerate(import_providers):
            await _create_imported_provider(db, imp, index, overwrite=True)
            created += 1
    else:
        existing_providers = await oauth_service.list_providers(db)
        existing_by_slug = {p.slug: p for p in existing_providers}

        for index, imp in enumerate(import_providers):
            slug = imp.get("slug")
            if not slug:
                continue
            existing = existing_by_slug.get(slug)
            if existing is None:
                await _create_imported_provider(db, imp, index, overwrite=False)
                created += 1
            elif await _update_imported_provider(db, existing, imp, index):
                updated += 1

    return created, updated, deleted, accounts_deleted


async def import_config(
    db: AsyncSession,
    data: dict,
    mode: ImportMode,
    user_id: uuid.UUID,
    ip_address: str | None,
    *,
    preview_token: str | None = None,
) -> ImportResult:
    """Import configuration, applying settings and OAuth provider changes.

    Merge upserts settings and matches OAuth by slug; overwrite resets then
    reapplies both. Preview and apply share the same preflight plan; overwrite,
    and any import that would delete the stored embeddings, additionally require
    the signed token from a matching, current dry-run.
    """
    from app.core.persistent_config import (
        EMBEDDING_DIMS,
        EMBEDDING_MODEL,
        ENTERPRISE_ONLY_TABS,
        _registry,
        apply_side_effects_batch,
        provider_model_kwargs,
    )
    from app.modules.audit.service import (
        AuditEvent,
        audit_emit,
    )  # LAZY
    from app.processing.embeddings.service import (
        EmbeddingColumnRebuildError,
        EmbeddingChangeBusyError,
        embedding_change_lock,
        read_committed_embedding_pair,
        rebuild_column_or_restore,
    )

    # Invalid input, env-only mode and a stale preview get their own answer
    # whatever the lock state: the read-only preflight runs before the lock,
    # and again under the fence below, where its plan is the one applied.
    early_plan = await preflight_import(db, data, mode)
    if _requires_preview(early_plan, mode):
        _verify_preview_token(preview_token, early_plan, mode)

    # Taken before the settings fence and any write, so no request waits for
    # the lock's connection while holding locks another write may wait on.
    # The plan needs the fence, so the payload decides whether to lock.
    raw_settings = data.get("settings")
    names_embedding = isinstance(raw_settings, dict) and (
        EMBEDDING_DIMS.key in raw_settings or EMBEDDING_MODEL.key in raw_settings
    )
    reverted_on_failure: list[str] = []
    try:
        async with embedding_change_lock(mode == "overwrite" or names_embedding, db=db):
            # Database-enforced write fence covering state recompute, confirmation
            # check, and apply — otherwise a concurrent transaction could commit
            # after the state read against an already-stale token.
            await acquire_config_import_lock(db)
            plan = await preflight_import(
                db,
                data,
                mode,
                lock_dependent_accounts=mode == "overwrite",
            )
            if _requires_preview(plan, mode):
                _verify_preview_token(preview_token, plan, mode)

            # A width already stored but not matching the live column is still
            # applied: the rebuild below reconciles it.
            reconciles_width = EMBEDDING_DIMS.key in plan.validated_settings and (
                EMBEDDING_DIMS.key not in plan.settings_to_apply
                and any(
                    change["key"] == EMBEDDING_DIMS.key
                    and change.get("reason_code") == "embedding_width_changed"
                    for change in plan.setting_changes
                )
            )
            settings_no_change = (
                len(plan.validated_settings)
                - len(plan.settings_to_apply)
                - int(reconciles_width)
            )
            settings_skipped = (
                len(plan.skipped_unknown)
                + len(plan.skipped_restricted)
                + settings_no_change
            )
            settings_applied = len(plan.settings_to_apply) + int(reconciles_width)

            # set()/reset() with commit=False defer their side effects (cache
            # invalidation, _on_change hooks, rate-limit warm): run before the
            # commit, they flip process-local state a rollback wouldn't restore.
            deferred_side_effects: list = []

            # One pass in registry order, so the provider reaches its final value
            # before a model setting that resolves against it is written or reset.
            # Audits record the values from before the import.
            resets = [
                cfg
                for cfg in _registry
                if mode == "overwrite"
                and cfg.key not in plan.validated_settings
                and (plan.caller_is_enterprise or cfg.tab not in ENTERPRISE_ONLY_TABS)
            ]
            touched = [
                cfg
                for cfg in _registry
                if cfg.key in plan.settings_to_apply or cfg in resets
            ]
            before = {cfg.key: await cfg.get(db) for cfg in touched}
            snapshot = plan.prospective_settings
            # An import that names the width reconciles the column even when the
            # setting already holds it; the rebuild compares against the live
            # column.
            carries_dims = (
                EMBEDDING_DIMS.key in plan.validated_settings
                or EMBEDDING_DIMS in resets
            )
            embedding_before = new_dims = None
            if carries_dims:
                embedding_before = await read_committed_embedding_pair(
                    db, with_model=EMBEDDING_MODEL in touched
                )
                reverted_on_failure = [EMBEDDING_DIMS.key]
                if EMBEDDING_MODEL in touched:
                    reverted_on_failure.append(EMBEDDING_MODEL.key)
                new_dims = plan.validated_settings.get(
                    EMBEDDING_DIMS.key, EMBEDDING_DIMS.env_default
                )
            for cfg in touched:
                if cfg.key in plan.settings_to_apply:
                    value = plan.settings_to_apply[cfg.key]
                    await cfg.set(
                        db,
                        value,
                        user_id=user_id,
                        ip_address=ip_address,
                        commit=False,
                        old_value=before[cfg.key],
                        **provider_model_kwargs(cfg, snapshot),
                    )
                    deferred_side_effects.append((cfg, value))
                else:
                    await cfg.reset(
                        db,
                        user_id=user_id,
                        ip_address=ip_address,
                        commit=False,
                        old_value=before[cfg.key],
                        **provider_model_kwargs(cfg, snapshot),
                    )
                    deferred_side_effects.append((cfg, cfg.env_default))

            (
                oauth_created,
                oauth_updated,
                oauth_deleted,
                oauth_accounts_deleted,
            ) = await _apply_oauth_providers(db, plan.providers_to_apply, mode)
            if oauth_accounts_deleted != plan.oauth_accounts_deleted:
                # Should be unreachable given the provider table fence plus
                # dependent-row share locks. Fail closed rather than under-report
                # a destructive cascade if a future write path bypasses those
                # invariants.
                raise ConfigPreviewError(
                    "OAuth account links changed during import; preview the configuration again."
                )

            # One aggregate import event, same transaction as the settings,
            # per-setting audit rows, and OAuth mutations: either all of them
            # are durable or none.
            await audit_emit(
                db,
                AuditEvent(
                    user_id=user_id,
                    action="config_import",
                    resource_type="config",
                    details={
                        "mode": mode,
                        "settings_applied": settings_applied,
                        "settings_skipped_unknown": plan.skipped_unknown,
                        "settings_skipped_restricted": plan.skipped_restricted,
                        "oauth_created": oauth_created,
                        "oauth_updated": oauth_updated,
                        "oauth_deleted": oauth_deleted,
                        "oauth_accounts_deleted": oauth_accounts_deleted,
                    },
                    ip_address=ip_address,
                ),
            )

            # Single commit for config changes and all associated audit rows.
            await db.commit()

            # One eviction for the whole import rather than a per-key loop,
            # which would widen the cache/DB mismatch window.
            await apply_side_effects_batch(deferred_side_effects)

            if carries_dims:
                await rebuild_column_or_restore(
                    db,
                    new_dims,
                    embedding_before,
                    user_id=user_id,
                    ip_address=ip_address,
                )
    except EmbeddingChangeBusyError as exc:
        raise ConfigBusyError(str(exc)) from exc
    except EmbeddingColumnRebuildError as exc:
        # The aggregate event above counted the settings the restore reverted.
        await audit_emit(
            db,
            AuditEvent(
                user_id=user_id,
                action="config_import",
                resource_type="config",
                details={"mode": mode, "settings_reverted": reverted_on_failure},
                ip_address=ip_address,
            ),
        )
        await db.commit()
        raise ConfigApplyError(f"{exc} The rest of the import was applied.") from exc

    logger.info(
        "config_imported",
        mode=mode,
        settings_applied=settings_applied,
        settings_skipped=settings_skipped,
        settings_skipped_unknown=plan.skipped_unknown,
        settings_skipped_restricted=plan.skipped_restricted,
        oauth_created=oauth_created,
        oauth_updated=oauth_updated,
        oauth_deleted=oauth_deleted,
        oauth_accounts_deleted=oauth_accounts_deleted,
    )

    return ImportResult(
        settings_applied=settings_applied,
        settings_skipped=settings_skipped,
        settings_skipped_restricted=plan.skipped_restricted,
        oauth_created=oauth_created,
        oauth_updated=oauth_updated,
        oauth_deleted=oauth_deleted,
        oauth_accounts_deleted=oauth_accounts_deleted,
    )


OIDC_PROBE_TIMEOUT = 5.0


async def check_oidc_endpoint(provider: Any) -> None:
    """Probe an OIDC provider's discovery or authorize endpoint.

    Raises on failure so the _probe wrapper captures the error.
    """
    from app.platform.security import (
        make_safe_client,
        validate_url_for_ssrf,
    )

    endpoint = provider.discovery_url or provider.authorize_url
    if endpoint:
        await validate_url_for_ssrf(endpoint)

    async with make_safe_client(timeout=OIDC_PROBE_TIMEOUT) as client:
        if provider.discovery_url:
            resp = await client.get(provider.discovery_url, follow_redirects=False)
            resp.raise_for_status()
        elif provider.authorize_url:
            resp = await client.head(provider.authorize_url, follow_redirects=False)
            if resp.status_code not in (200, 301, 302):
                raise httpx.HTTPStatusError(
                    f"Unexpected status {resp.status_code}",
                    request=resp.request,
                    response=resp,
                )
        else:
            raise ValueError("Provider has no discovery_url or authorize_url")


async def validate_connectivity(db: AsyncSession) -> ConnectivityResult:
    """Validate storage, cache, credential handoff, and enabled OIDC providers.

    Probes run concurrently. Failures return error details rather than raising.
    """
    from app.modules.auth.oauth import service as oauth_service
    from app.observability.health.service import (
        _check_cache,
        _check_storage,
        _include_probe_errors,
        _probe,
    )
    from app.platform.refresh.credentials import probe_credential_store

    error_token = _include_probe_errors.set(True)
    try:
        storage_result, cache_result, credential_store_result = await asyncio.gather(
            _probe("storage", _check_storage()),
            _probe("cache", _check_cache()),
            _probe("credential_store", probe_credential_store()),
        )
    finally:
        _include_probe_errors.reset(error_token)

    providers = await oauth_service.list_providers(db, enabled_only=True)
    oidc_results: dict[str, ServiceProbeResult] = {}

    if providers:
        oidc_probes = await asyncio.gather(
            *[_probe(p.slug, check_oidc_endpoint(p)) for p in providers]
        )
        for provider, result in zip(providers, oidc_probes):
            oidc_results[provider.slug] = ServiceProbeResult(
                name=provider.slug, **result
            )

    return ConnectivityResult(
        storage=ServiceProbeResult(name="storage", **storage_result),
        cache=ServiceProbeResult(name="cache", **cache_result),
        credential_store=ServiceProbeResult(
            name="credential_store", **credential_store_result
        ),
        oidc_providers=oidc_results,
    )
