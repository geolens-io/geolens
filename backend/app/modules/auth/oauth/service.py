"""CRUD service for OAuth provider configuration and user account linking."""

import ipaddress
import os
import secrets
import uuid
from collections.abc import Mapping
from urllib.parse import urlparse

import structlog
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import undefer_group

from app.core.edition import is_enterprise
from app.core.persistent_config import ALLOWED_EMAIL_DOMAINS, REGISTRATION_ENABLED
from app.platform.domain_validation import is_email_allowed
from app.modules.auth.account_names import lock_account_names
from app.modules.auth.models import Role, User, UserRole
from app.modules.auth.oauth.encryption import encrypt_secret
from app.modules.auth.oauth.models import OAuthAccount, OAuthProvider
from app.modules.auth.oauth.schemas import (
    IDP_MAPPING_ERROR,
    SAML_PROVIDER_ERROR,
    SAML_PROVIDER_FIELDS,
    OAuthProviderCreate,
    OAuthProviderUpdate,
)

# GitHub OAuth2 fixed endpoints.
GITHUB_AUTHORIZE_URL = "https://github.com/login/oauth/authorize"
GITHUB_TOKEN_URL = "https://github.com/login/oauth/access_token"
GITHUB_USERINFO_URL = "https://api.github.com/user"
# Emails endpoint is derived from the (possibly provider-configured) user
# endpoint at call time; see _resolve_github_identity. Default scope:
# read:user for /user, user:email for /user/emails (needed when the primary
# email is private and email is null on /user).
GITHUB_DEFAULT_SCOPE = "read:user user:email"

_OAUTH_ENDPOINT_FIELDS = (
    "discovery_url",
    "authorize_url",
    "token_url",
    "userinfo_url",
)
_GITHUB_PUBLIC_HOSTS = frozenset({"github.com", "api.github.com"})


class OAuthProviderConfigurationError(ValueError):
    """An OAuth provider configuration violates a security invariant."""


class OAuthCredentialDestinationError(OAuthProviderConfigurationError):
    """A credential destination changed without an explicit secret rotation."""


def _url_origin(url: str | None) -> tuple[str, str, int] | None:
    if not url:
        return None
    try:
        parsed = urlparse(url)
        port = parsed.port
    except ValueError as exc:
        raise OAuthProviderConfigurationError(
            "OAuth endpoint has an invalid port"
        ) from exc
    if not parsed.hostname:
        raise OAuthProviderConfigurationError("OAuth endpoint must include a host")
    if parsed.username is not None or parsed.password is not None:
        raise OAuthProviderConfigurationError(
            "OAuth endpoint URLs must not contain credentials"
        )
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise OAuthProviderConfigurationError(
            "OAuth endpoint URLs must use http or https"
        )
    return scheme, parsed.hostname.lower(), port or (443 if scheme == "https" else 80)


def _reject_obvious_internal_endpoint(url: str | None) -> None:
    """Reject literal/local endpoint targets without performing configuration-time DNS.

    Full DNS validation and IP pinning happen immediately before every server-side
    request. Keeping CRUD validation network-independent preserves offline config
    management while still refusing unambiguous loopback/private destinations at
    submission time.
    """
    # E2E uses a per-run provider inside the test compose network. Keep this
    # escape hatch unavailable to production deployments.
    from app.core.config import settings as app_settings

    if (
        not app_settings.is_production
        and os.getenv("GEOLENS_E2E_ALLOW_PRIVATE_OAUTH_ENDPOINTS") == "true"
    ):
        return
    origin = _url_origin(url)
    if origin is None:
        return
    host = origin[1]
    if host == "localhost" or host.endswith(".localhost"):
        raise OAuthProviderConfigurationError(
            "OAuth endpoints cannot target private/internal networks"
        )
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return
    if (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_reserved
        or address.is_multicast
        or address in ipaddress.ip_network("100.64.0.0/10")
        or address in ipaddress.ip_network("fc00::/7")
        or address in ipaddress.ip_network("64:ff9b::/96")
    ):
        raise OAuthProviderConfigurationError(
            "OAuth endpoints cannot target private/internal networks"
        )


def _default_and_validate_github_endpoints(values: dict) -> None:
    """Apply GitHub.com defaults and pin any public-GitHub configuration.

    Custom endpoint triples remain supported for GitHub Enterprise. A provider
    that uses either public GitHub hostname, however, must use the exact canonical
    public endpoint triple; this prevents a partly overridden public configuration
    from becoming a credential redirect.
    """
    if values.get("provider_type") != "github":
        return
    if values.get("discovery_url"):
        raise OAuthProviderConfigurationError(
            "GitHub providers cannot use an OIDC discovery URL"
        )
    values["authorize_url"] = values.get("authorize_url") or GITHUB_AUTHORIZE_URL
    values["token_url"] = values.get("token_url") or GITHUB_TOKEN_URL
    values["userinfo_url"] = values.get("userinfo_url") or GITHUB_USERINFO_URL

    endpoints = (
        values["authorize_url"],
        values["token_url"],
        values["userinfo_url"],
    )
    hosts = {_url_origin(url)[1] for url in endpoints}
    if hosts & _GITHUB_PUBLIC_HOSTS and endpoints != (
        GITHUB_AUTHORIZE_URL,
        GITHUB_TOKEN_URL,
        GITHUB_USERINFO_URL,
    ):
        raise OAuthProviderConfigurationError(
            "Public GitHub providers must use the canonical GitHub endpoints"
        )


def _raw_provider_endpoint_values(
    provider: OAuthProvider | Mapping[str, object],
    updates: Mapping[str, object] | None = None,
) -> dict:
    """Project endpoint-bearing fields without rejecting a repairable legacy row."""
    if isinstance(provider, Mapping):
        values = {
            "provider_type": provider.get("provider_type"),
            **{field: provider.get(field) for field in _OAUTH_ENDPOINT_FIELDS},
        }
    else:
        values = {
            "provider_type": provider.provider_type,
            **{field: getattr(provider, field) for field in _OAUTH_ENDPOINT_FIELDS},
        }
    if updates:
        for field in ("provider_type", *_OAUTH_ENDPOINT_FIELDS):
            if field in updates:
                values[field] = updates[field]
    return values


def _provider_endpoint_values(
    provider: OAuthProvider | Mapping[str, object],
    updates: Mapping[str, object] | None = None,
) -> dict:
    """Project, normalize, and validate endpoint-bearing provider fields."""
    values = _raw_provider_endpoint_values(provider, updates)
    _default_and_validate_github_endpoints(values)
    if values.get("discovery_url") and any(
        values.get(field) for field in ("authorize_url", "token_url", "userinfo_url")
    ):
        raise OAuthProviderConfigurationError(
            "OAuth providers must use either discovery or explicit endpoints, not both"
        )
    for field in _OAUTH_ENDPOINT_FIELDS:
        _reject_obvious_internal_endpoint(values.get(field))
    return values


def has_authorization_endpoint(
    provider_type: object, discovery_url: object, authorize_url: object
) -> bool:
    """Whether a sign-in can be sent somewhere: a generic OIDC provider has no
    default endpoint, so it needs discovery or an explicit authorization URL."""
    return provider_type != "oidc" or bool(discovery_url or authorize_url)


def _require_authorization_endpoint(
    values: Mapping[str, object], enabled: object
) -> None:
    if enabled and not has_authorization_endpoint(
        values.get("provider_type"),
        values.get("discovery_url"),
        values.get("authorize_url"),
    ):
        raise OAuthProviderConfigurationError(
            "An enabled OIDC provider needs a discovery URL or an authorization endpoint"
        )


def _credential_destination_changed(
    current: Mapping[str, object], updated: Mapping[str, object]
) -> bool:
    if current.get("provider_type") != updated.get("provider_type"):
        return True

    def active_destinations(values: Mapping[str, object]) -> dict[str, tuple]:
        discovery_url = values.get("discovery_url")
        if isinstance(discovery_url, str) and discovery_url:
            active = {"discovery_url": _url_origin(discovery_url)}
            # Legacy mixed GitHub rows use discovery for token exchange but
            # still send the access token to their explicit identity endpoint.
            if values.get("provider_type") == "github":
                userinfo_url = values.get("userinfo_url")
                if isinstance(userinfo_url, str) and userinfo_url:
                    active["userinfo_url"] = _url_origin(userinfo_url)
            return active
        return {
            field: _url_origin(url)
            for field in ("token_url", "userinfo_url")
            if isinstance((url := values.get(field)), str) and url
        }

    current_active = active_destinations(current)
    updated_active = active_destinations(updated)
    for field, updated_origin in updated_active.items():
        if updated_origin != current_active.get(field):
            return True
    return False


def normalize_provider_create(data: OAuthProviderCreate) -> dict[str, object]:
    """Return the validated values that ``create_provider`` will persist.

    This is intentionally pure so config-import preflight can run the same
    endpoint and edition checks as apply without staging an ORM object.  The
    returned mapping contains write-only credentials when the caller supplied
    them; callers must never serialize it into a response or audit payload.
    """
    normalized: dict[str, object] = data.model_dump()
    is_saml = data.provider_type == "saml"
    has_saml_fields = any(
        field in data.model_fields_set or getattr(data, field) is not None
        for field in SAML_PROVIDER_FIELDS
    )
    if not is_enterprise() and (is_saml or has_saml_fields):
        raise OAuthProviderConfigurationError(SAML_PROVIDER_ERROR)
    has_paid_idp_mapping = data.group_claim is not None or (
        data.group_role_mapping is not None and data.group_role_mapping != {}
    )
    if not is_enterprise() and has_paid_idp_mapping:
        raise OAuthProviderConfigurationError(IDP_MAPPING_ERROR)

    endpoint_values = _provider_endpoint_values(normalized)
    _require_authorization_endpoint(endpoint_values, data.enabled)
    for field in _OAUTH_ENDPOINT_FIELDS:
        normalized[field] = endpoint_values[field]

    if data.provider_type == "github" and data.scopes == "openid profile email":
        normalized["scopes"] = GITHUB_DEFAULT_SCOPE

    return normalized


def normalize_provider_update(
    provider: OAuthProvider,
    data: OAuthProviderUpdate,
) -> dict[str, object]:
    """Return the validated values that ``update_provider`` will persist.

    Validation depends on the current provider (not just the request schema):
    existing SAML rows remain edition-gated and an OAuth credential destination
    cannot move without an explicit secret rotation.  Keeping this logic pure
    lets config dry-run and apply consume the exact same normalization contract.
    """
    update_data: dict[str, object] = data.model_dump(exclude_unset=True)
    if not is_enterprise() and (
        provider.provider_type == "saml"
        or update_data.get("provider_type") == "saml"
        or any(field in update_data for field in SAML_PROVIDER_FIELDS)
    ):
        raise OAuthProviderConfigurationError(SAML_PROVIDER_ERROR)
    has_paid_idp_mapping = update_data.get("group_claim") is not None or (
        update_data.get("group_role_mapping") is not None
        and update_data.get("group_role_mapping") != {}
    )
    if not is_enterprise() and has_paid_idp_mapping:
        raise OAuthProviderConfigurationError(IDP_MAPPING_ERROR)

    current_endpoints = _raw_provider_endpoint_values(provider)
    updated_endpoints = _provider_endpoint_values(provider, update_data)
    enabled = update_data.get("enabled")
    _require_authorization_endpoint(
        updated_endpoints, provider.enabled if enabled is None else enabled
    )
    destination_changed = _credential_destination_changed(
        current_endpoints, updated_endpoints
    )
    replacement_secret = update_data.get("client_secret")
    if (
        updated_endpoints["provider_type"] != "saml"
        and destination_changed
        and not replacement_secret
    ):
        raise OAuthCredentialDestinationError(
            "client_secret must be provided when changing an OAuth credential destination origin"
        )

    # Persist the normalized/defaulted endpoint set used for the security
    # comparison, including canonical public-GitHub defaults.
    for field in _OAUTH_ENDPOINT_FIELDS:
        update_data[field] = updated_endpoints[field]
    return update_data


async def validate_provider_server_endpoints(provider: OAuthProvider) -> None:
    from app.platform.security import validate_url_for_ssrf

    values = _provider_endpoint_values(provider)
    for field in _OAUTH_ENDPOINT_FIELDS:
        url = values.get(field)
        if isinstance(url, str) and url:
            await validate_url_for_ssrf(url)


async def _is_manage_settings_admin(db: AsyncSession, user: User) -> bool:
    """Return True if *user* holds the manage_settings capability.

    Used for break-glass exemptions in the SSO domain-enforcement paths.
    Lazy-imports to avoid circular dependencies.
    """
    from app.modules.auth.permissions import (
        MANAGE_SETTINGS,
        user_has_capability,
    )

    return await user_has_capability(db, user, MANAGE_SETTINGS)


logger = structlog.stdlib.get_logger(__name__)


class OAuthEmailUnverifiedError(Exception):
    """The provider did not verify an address required for linking or a domain allowlist."""


class OAuthDomainNotAllowedError(Exception):
    """Raised when an OAuth identity's email domain is not in a
    non-empty ``allowed_email_domains`` allowlist.

    Fires BEFORE any OAuthAccount lookup or user find/create (TOCTOU-free) —
    no user is ever provisioned for a disallowed domain. Router redirects with
    ``error=domain_not_allowed``; the attempted email is never logged.
    """


class OAuthRegistrationDisabledError(Exception):
    """Raised when an unknown OAuth identity would be provisioned
    while self-serve registration is switched off.

    Only NEW identities are refused — a returning user with an existing
    OAuthAccount link, or an identity matching an existing account by verified
    email, still signs in. The gate is about creating accounts, not about
    locking out existing ones.

    Applies to the SAML overlay too, since it provisions through this same
    function: the switch answers whether a sign-in may create an account,
    independent of which protocol carried the assertion.

    Router redirects with ``error=registration_disabled`` and an audit row
    naming the reason; no email or subject is logged.
    """


class OAuthAccountNotLinkableError(Exception):
    """Raised when a verified IdP email matches an existing account whose own
    address is unverified, so the identity is not linked to it.

    Router redirects with ``error=account_not_linkable``.
    """


class OAuthAccountInactiveError(Exception):
    """Raised when the account an SSO identity resolves to is not active.

    No session is issued. Router redirects with ``error=account_inactive``.
    """


class OAuthSubjectMissingError(Exception):
    """Raised when an identity has no usable subject.

    That is a ``sub`` that is missing, blank, of an unusable type, or whose
    storage key is longer than the link column. The subject keys the account
    link, so a missing one would match whichever account was linked first.
    Router redirects with ``error=oauth_failed``.
    """


async def create_provider(
    db: AsyncSession,
    data: OAuthProviderCreate,
    public_app_url: str = "http://localhost:8080",
) -> OAuthProvider:
    """Create a new OAuth or SAML provider, encrypting credentials.

    OAuth providers (oidc/google/microsoft) require client_id + client_secret,
    Fernet-encrypted via ``client_secret_encrypted``.

    SAML providers require the 4 SAML fields (``idp_entity_id``,
    ``idp_sso_url``, ``idp_certificate``, ``sp_entity_id``); the IdP cert is
    Fernet-encrypted. ``client_id``/``client_secret_encrypted`` get
    placeholder strings for SAML rows since those DB columns are NOT-NULL.

    The edition gate is repeated here (not just at the schema layer) because
    internal callers can invoke this service without schema validation.
    """
    normalized = normalize_provider_create(data)
    is_saml = normalized["provider_type"] == "saml"

    # The client columns are NOT NULL, so SAML rows carry placeholder strings.
    client_id_value = normalized["client_id"] if not is_saml else "saml-no-client-id"
    raw_client_secret = normalized.get("client_secret")
    client_secret_value = (
        encrypt_secret(str(raw_client_secret))
        if raw_client_secret
        else encrypt_secret("saml-no-client-secret")
    )

    provider = OAuthProvider(
        slug=normalized["slug"],
        display_name=normalized["display_name"],
        provider_type=normalized["provider_type"],
        client_id=client_id_value,
        client_secret_encrypted=client_secret_value,
        discovery_url=normalized["discovery_url"],
        authorize_url=normalized["authorize_url"],
        token_url=normalized["token_url"],
        userinfo_url=normalized["userinfo_url"],
        # idp_certificate is Fernet-encrypted; the other 3 SAML fields are
        # plaintext (entity IDs and a public URL, not credentials).
        idp_entity_id=normalized["idp_entity_id"],
        idp_sso_url=normalized["idp_sso_url"],
        idp_certificate=(
            encrypt_secret(str(normalized["idp_certificate"]))
            if normalized["idp_certificate"]
            else None
        ),
        sp_entity_id=normalized["sp_entity_id"],
        scopes=normalized["scopes"],
        default_role=normalized["default_role"],
        group_claim=normalized["group_claim"],
        group_role_mapping=normalized["group_role_mapping"],
        enabled=normalized["enabled"],
    )
    db.add(provider)
    await db.flush()
    await db.refresh(provider)
    return provider


async def get_provider_by_slug(db: AsyncSession, slug: str) -> OAuthProvider | None:
    result = await db.execute(select(OAuthProvider).where(OAuthProvider.slug == slug))
    return result.scalar_one_or_none()


async def get_provider_by_id(
    db: AsyncSession, provider_id: uuid.UUID
) -> OAuthProvider | None:
    result = await db.execute(
        select(OAuthProvider).where(OAuthProvider.id == provider_id)
    )
    return result.scalar_one_or_none()


async def list_providers(
    db: AsyncSession,
    enabled_only: bool = False,
    *,
    include_saml_fields: bool = False,
) -> list[OAuthProvider]:
    """List OAuth providers, optionally loading the deferred SAML field group."""
    query = select(OAuthProvider).order_by(OAuthProvider.display_name)
    if include_saml_fields:
        query = query.options(undefer_group("saml"))
    if enabled_only:
        query = query.where(OAuthProvider.enabled.is_(True))
    result = await db.execute(query)
    return list(result.scalars().all())


async def get_enabled_providers(db: AsyncSession) -> list[OAuthProvider]:
    return await list_providers(db, enabled_only=True)


async def lock_enabled_providers(
    db: AsyncSession, *, including: uuid.UUID | None = None
) -> list[uuid.UUID]:
    """Row-lock every currently-enabled provider (``FOR UPDATE``) and return
    the ids of those a sign-in page offers, the ones that count as a way in.

    ``including`` locks that provider too, in the same id order, so a caller
    about to change it decides from its committed state rather than from an
    earlier read.

    Serializes the three SSO lockout guards (password-disable, provider-disable,
    provider-delete) at the Postgres row-lock level, closing the check-then-act
    race without a global advisory lock.

    Caller MUST invoke this BEFORE reading ``password_login_enabled`` so a
    concurrent password-disable is serialized rather than read stale.
    ``ORDER BY id`` gives a deterministic lock order so two callers can't
    deadlock. Transaction-scoped; releases on commit/rollback.
    """
    from app.modules.auth.oauth.sign_in_methods import offered_at_sign_in

    wanted = OAuthProvider.enabled.is_(True)
    if including is not None:
        wanted = or_(wanted, OAuthProvider.id == including)
    result = await db.execute(
        select(
            OAuthProvider.id,
            OAuthProvider.provider_type,
            OAuthProvider.enabled,
            OAuthProvider.discovery_url,
            OAuthProvider.authorize_url,
        )
        .where(wanted)
        .order_by(OAuthProvider.id)
        .with_for_update()
    )
    return [row.id for row in result.all() if row.enabled and offered_at_sign_in(row)]


async def update_provider(
    db: AsyncSession,
    provider: OAuthProvider,
    data: OAuthProviderUpdate,
) -> OAuthProvider:
    """Update an OAuth or SAML provider. Re-encrypts secrets if provided.

    Both ``client_secret`` (OAuth) and ``idp_certificate`` (SAML) are
    Fernet-encrypted before storage if present in the update body. Other
    fields flow through the standard ``setattr`` loop.
    """
    # Serialize updates to the same provider row. Besides preventing lost
    # updates, populate_existing refreshes the supplied ORM instance after the
    # lock wait so the credential-origin comparison always uses current state.
    locked_result = await db.execute(
        select(OAuthProvider)
        .where(OAuthProvider.id == provider.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    provider = locked_result.scalar_one()

    update_data = normalize_provider_update(provider, data)

    if "client_secret" in update_data:
        raw_secret = update_data.pop("client_secret")
        if raw_secret is not None:
            provider.client_secret_encrypted = encrypt_secret(raw_secret)

    if "idp_certificate" in update_data:
        raw_cert = update_data.pop("idp_certificate")
        if raw_cert is not None:
            provider.idp_certificate = encrypt_secret(raw_cert)

    for field, value in update_data.items():
        setattr(provider, field, value)

    await db.flush()
    await db.refresh(provider)
    return provider


async def delete_provider(db: AsyncSession, provider: OAuthProvider) -> None:
    """Delete an OAuth provider (cascades to oauth_accounts)."""
    await db.delete(provider)
    await db.flush()


async def _resolve_github_identity(
    token: dict, userinfo_url: str | None = None
) -> dict:
    """Resolve a GitHub user's primary+verified email into a normalized userinfo dict.

    GitHub's /user endpoint omits email when private, and even when present it
    may be unverified. Fetches /user/emails and accepts ONLY the entry that is
    BOTH primary AND verified, the only address that can't be used for
    account takeover via an attacker-added unverified email. Raises
    ValueError if none exists, which router.py's broad except turns into an
    oauth_failed redirect.

    token must include "access_token" (from client.authorize_access_token).
    Returns sub/email/name/email_verified (email_verified is always True,
    enforced by the primary+verified guard).
    """
    access_token = token.get("access_token")
    if not access_token:
        raise ValueError("GitHub token response missing access_token")

    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    # Use the provider's configured user endpoint (GitHub Enterprise sets a
    # custom userinfo_url) so an enterprise access token is never sent to the
    # hard-coded public api.github.com. Falls back to the public API if unset.
    user_url = userinfo_url or GITHUB_USERINFO_URL
    emails_url = user_url.rstrip("/") + "/emails"

    # Admin-configured URL: use the SSRF-safe transport and disable redirects
    # so DNS rebinding or a redirect can't retarget the bearer token elsewhere.
    from app.platform.security import make_safe_client

    async with make_safe_client() as client:
        user_resp = await client.get(user_url, headers=headers, follow_redirects=False)
        user_resp.raise_for_status()
        user_data = user_resp.json()

        # /user returns email=null when set private (the common case), hence
        # the separate /user/emails fetch below.
        emails_resp = await client.get(
            emails_url, headers=headers, follow_redirects=False
        )
        emails_resp.raise_for_status()
        emails_data = emails_resp.json()

    # GitHub sends an integer id. Anything but an integer or its text is
    # refused here: ``True`` would become the shared subject "True".
    github_id = user_data.get("id")
    if (
        isinstance(github_id, bool)
        or not isinstance(github_id, (int, str))
        or not str(github_id).strip()
        or github_id == 0
    ):
        raise ValueError("GitHub /user response missing id")

    primary_verified = next(
        (
            entry
            for entry in emails_data
            if entry.get("primary") is True and entry.get("verified") is True
        ),
        None,
    )
    if primary_verified is None:
        raise ValueError(
            "GitHub account has no primary+verified email — cannot authenticate. "
            "Please verify your primary email address on GitHub and try again."
        )

    email = primary_verified["email"]
    name = user_data.get("name") or user_data.get("login", "")

    return {
        "sub": str(github_id),
        "email": email,
        "name": name,
        "email_verified": True,  # enforced by the primary+verified guard above
    }


def _generate_username(display_name: str | None, email: str | None) -> str:
    if email:
        return email.split("@")[0]
    if display_name:
        # Lowercase, replace spaces with underscores, keep alphanumeric + underscore
        cleaned = "".join(
            c if c.isalnum() or c == "_" else "_"
            for c in display_name.lower().replace(" ", "_")
        )
        return cleaned or "oauth_user"
    return "oauth_user"


_ROLE_RANK = {"viewer": 0, "editor": 1, "admin": 2}


def _resolve_role(
    groups: list[str] | None,
    mapping: dict | None,
    default: str,
) -> str:
    """Return the most privileged role among the user's mapped groups, else default.

    JSONB keeps no key order, so precedence comes from the roles themselves:
    admin, then editor, then viewer; any other name ranks lowest, by name.
    """
    matched = [mapping[group] for group in groups or () if group in (mapping or {})]
    if not matched:
        return default
    return max(matched, key=lambda role: (_ROLE_RANK.get(str(role), -1), str(role)))


async def _reconcile_mapped_role(
    db: AsyncSession,
    provider: OAuthProvider,
    user: User,
    groups: list[str] | None,
) -> None:
    """Re-apply ``group_role_mapping`` on a returning user's login.

    Without this the mapping would only run at JIT creation, and removing
    someone from the IdP group would never demote them. Four preconditions,
    all load-bearing, must hold before a role is touched:

    * ``is_enterprise()`` — group mapping is an enterprise capability.
    * mapping is NON-EMPTY — with none configured, GeoLens is the system of
      record and a local promotion is never undone by a login.
    * groups claim is PRESENT — ``_resolve_role(None, ...)`` returns
      ``default_role``, so an IdP that omits the claim would otherwise demote
      everyone who signs in during the omission. An asserted EMPTY list
      resolves to the default; no claim means no evidence either way.
    * account is OAuth-provisioned — a local account merely linked by verified
      email keeps the roles a GeoLens admin gave it.

    Goes through ``AdminService.set_role_from_identity_provider`` rather than
    assigning ``user.roles`` directly, so it inherits the admin-lifecycle
    advisory lock, the last-admin rule, and the ``key_epoch`` bump, without
    which an API key minted as a viewer would silently gain admin on the next
    login.

    Every outcome is recorded: a structured log line, an
    ``oauth.role.changed`` audit row on a move, and
    ``oauth.role.change_refused`` when the last-admin rule holds the role.
    Neither carries a claim value.
    """
    if not is_enterprise():
        return
    mapping = provider.group_role_mapping
    if not mapping:
        return
    if groups is None:
        return
    if user.auth_provider != "oauth":
        return

    resolved = _resolve_role(groups, mapping, provider.default_role)

    current = list(user.roles)
    if len(current) == 1 and current[0].name == resolved:
        return

    known_role = await db.scalar(select(Role.id).where(Role.name == resolved))
    if known_role is None:
        # Mapping names a role this deployment lacks; refusing is the safe
        # answer (no silent demotion, no inventing roles). Checked here so
        # the operator's message names the mapping.
        logger.warning(
            "OAuth login: mapped role does not exist, leaving roles unchanged",
            provider=provider.slug,
            user_id=str(user.id),
            mapped_role=resolved,
        )
        return

    # Deferred to keep the import graph acyclic: admin/service.py already
    # imports from auth/providers/local.py.
    from app.modules.admin.service import AdminService  # noqa: PLC0415
    from app.modules.audit.service import AuditEvent, audit_emit  # noqa: PLC0415

    outcome = await AdminService(db).set_role_from_identity_provider(user, resolved)
    await db.flush()
    await db.refresh(user, attribute_names=["roles"])

    # Roles as captured UNDER the lock, so two concurrent callbacks don't both
    # describe a transition that already happened.
    previous = outcome.previous_roles

    if not outcome.applied:
        # Last active admin: an IdP assertion cannot remove the deployment's
        # only way back in. Role stands; this row is how an operator learns
        # the mapping and the account list disagree.
        logger.warning(
            "OAuth login: mapped demotion refused, account is the last admin",
            provider=provider.slug,
            user_id=str(user.id),
            previous_roles=previous,
            mapped_role=resolved,
        )
        await audit_emit(
            db,
            AuditEvent(
                user_id=user.id,
                action="oauth.role.change_refused",
                resource_type="user",
                resource_id=user.id,
                details={
                    "provider_slug": provider.slug,
                    "current_roles": previous,
                    "mapped_role": resolved,
                    "reason": "last_admin",
                },
            ),
        )
        return

    if not outcome.changed:
        # Already at the mapped role: the second of two concurrent callbacks
        # lands here after the first applied it.
        return

    logger.info(
        "OAuth login: role re-evaluated from IdP group mapping",
        provider=provider.slug,
        user_id=str(user.id),
        previous_roles=previous,
        new_role=resolved,
    )

    await audit_emit(
        db,
        AuditEvent(
            user_id=user.id,
            action="oauth.role.changed",
            resource_type="user",
            resource_id=user.id,
            details={
                "provider_slug": provider.slug,
                "previous_roles": previous,
                "new_role": resolved,
                "reason": "group_role_mapping",
            },
        ),
    )


_AZURE_MULTITENANT_AUTHORITIES = ("/common/", "/organizations/")


def is_azure_multitenant(provider_type: str, discovery_url: str | None) -> bool:
    """True for Azure multitenant Microsoft (``/common/``, ``/organizations/``).

    These authorities accept identities from many tenants and advertise a
    templated issuer, unlike a tenant-specific (or ``/consumers/``) authority
    whose issuer is fixed. Both the relaxed id_token ``iss`` check and the
    tenant-partitioned account subject are gated on this (geolens#303).
    """
    if provider_type != "microsoft":
        return False
    disco = (discovery_url or "").lower()
    return any(authority in disco for authority in _AZURE_MULTITENANT_AUTHORITIES)


_SUBJECT_MAX_LENGTH: int = OAuthAccount.__table__.c.subject.type.length


def oauth_account_subject(
    provider_type: str, discovery_url: str | None, userinfo: dict
) -> str:
    """Stable per-provider key for ``OAuthAccount.subject``.

    For Azure multitenant Microsoft the bare ``sub`` is not globally unique
    across tenants, so two users in different tenants sharing a ``sub`` would
    collide on ``(provider_id, subject)``: a cross-tenant account takeover.
    Prefixes with tenant id for multitenant Microsoft; every other provider
    keeps the bare ``sub``. A non-blank string is kept as sent and an integer
    (some OAuth2 servers send one) as its decimal text; anything else, or a
    key longer than the link column, raises ``OAuthSubjectMissingError``.
    """
    sub = userinfo.get("sub")
    if isinstance(sub, int) and not isinstance(sub, bool):
        sub = str(sub)
    if not isinstance(sub, str) or not sub.strip():
        raise OAuthSubjectMissingError("OAuth identity has no subject")
    key = sub
    if is_azure_multitenant(provider_type, discovery_url):
        tid = str(userinfo.get("tid", "")).strip()
        if tid:
            key = f"{tid}:{sub}"
    # PostgreSQL stores an overlong varchar by dropping trailing spaces, so a
    # longer key could be stored as, and later match, a shorter one.
    if len(key) > _SUBJECT_MAX_LENGTH:
        raise OAuthSubjectMissingError("OAuth identity subject is too long")
    return key


class OAuthIssuerError(ValueError):
    """Raised when an Azure multitenant id_token's resolved issuer is invalid."""


def verify_azure_multitenant_issuer(
    provider_type: str, discovery_url: str | None, claims: dict
) -> None:
    """Re-assert the resolved per-tenant issuer for Azure multitenant tokens.

    id_token ``iss`` pinning is relaxed at parse time (joserfc can't substitute
    ``{tenantid}`` via a validator), so this verifies ``iss`` matches the
    tenant-substituted template against the token's own ``tid``. Rejects a
    token whose ``iss``/``tid`` disagree, since the account key is derived
    from ``tid:sub``. No-op for non-multitenant providers.
    """
    if not is_azure_multitenant(provider_type, discovery_url):
        return
    tid = str(claims.get("tid", "")).strip()
    iss = str(claims.get("iss", "")).strip()
    if not tid or iss != f"https://login.microsoftonline.com/{tid}/v2.0":
        raise OAuthIssuerError("Azure multitenant issuer/tid mismatch")


async def find_or_create_oauth_user(
    db: AsyncSession,
    provider: OAuthProvider,
    userinfo: dict,
    token: dict,
) -> User:
    """Find or create a GeoLens user from OAuth userinfo.

    Three-step resolution:
    1. Existing OAuthAccount link (returning user) -> return linked user
    2. Email match -> link to the existing user when its own address is
       verified, return user
    3. New user -> create user with default_role, create OAuthAccount

    Group claims are mapped to roles per provider config.

    Raises ``OAuthAccountInactiveError`` rather than return an account that
    is not active, so no caller issues it a session.

    Steps 1 and 2 both yield an EXISTING account and both call
    ``_reconcile_mapped_role``; step 3 sets the role inline via
    ``_resolve_role``. Any return path for an existing user needs the
    reconcile call, or a first-time cross-provider link keeps its old role for
    the session.
    """
    subject = oauth_account_subject(
        provider.provider_type, provider.discovery_url, userinfo
    )
    email = userinfo.get("email")
    display_name = userinfo.get("name")

    groups: list[str] | None = None
    if provider.group_claim:
        groups = userinfo.get(provider.group_claim)
        if isinstance(groups, str):
            groups = [groups]

    # Step 1: Check existing OAuth link
    result = await db.execute(
        select(OAuthAccount).where(
            OAuthAccount.provider_id == provider.id,
            OAuthAccount.subject == subject,
        )
    )
    existing_link = result.scalar_one_or_none()
    # No legacy bare-sub fallback for Microsoft multitenant: a bare-sub match
    # can't prove same-tenant and would reintroduce the cross-tenant collision
    # the tid: prefix prevents.
    if existing_link is not None:
        returning_user = existing_link.user
        if not returning_user.is_active or returning_user.status != "active":
            raise OAuthAccountInactiveError("The linked account is not active.")

        # The domain check also applies to RETURNING users, falling back to the
        # stored User.email so an omitted email claim can't bypass it. The
        # break-glass exemption below is for RETURNING manage_settings admins
        # only; a NEW (JIT) identity has no principal yet and must satisfy the
        # allowlist.
        #
        # Prefer the IdP email claim ONLY when verified: an unverified
        # caller-controlled claim must not satisfy the allowlist for a
        # returning user whose stored email is disallowed.
        claim_trusted = email is not None and userinfo.get("email_verified") is True
        check_email = email if claim_trusted else returning_user.email
        if check_email is None:
            # No claim and no stored email: cannot enforce, so warn operators
            # to investigate IdP misconfiguration.
            logger.warning(
                "OAuth login: domain enforcement skipped — no email claim and no stored email",
                provider=provider.slug,
                user_id=str(returning_user.id),
            )
        else:
            # Cache-bypass: enforcement reads committed state (see auth login gate).
            domains = await ALLOWED_EMAIL_DOMAINS.get_uncached(db)
            if not is_email_allowed(check_email, domains):
                # Break-glass for manage_settings admins.
                if not await _is_manage_settings_admin(db, returning_user):
                    raise OAuthDomainNotAllowedError(
                        "OAuth identity email domain is not in the allowed_email_domains allowlist."
                    )
                logger.info(
                    "OAuth login: returning manage_settings admin exempt from domain check",
                    provider=provider.slug,
                    user_id=str(returning_user.id),
                )

        # Converge pre-JIT accounts missing email_verified, only when the IdP
        # asserts verification for the SAME stored address and only for
        # OAuth-provisioned users: a link never flips a local account's own
        # verification state.
        if (
            claim_trusted
            and not returning_user.email_verified
            and returning_user.auth_provider == "oauth"
            and returning_user.email is not None
            and email is not None
            and returning_user.email.lower() == email.lower()
        ):
            returning_user.email_verified = True
            await db.flush()

        await _reconcile_mapped_role(db, provider, returning_user, groups)

        logger.info(
            "OAuth login: existing link found",
            provider=provider.slug,
            user_id=str(returning_user.id),
        )
        return returning_user

    # Domain check for NEW (JIT) identities. Fires BEFORE the email_verified
    # collision guard and BEFORE provisioning (TOCTOU-free). Empty allowlist
    # -> always allowed. No break-glass: a NEW identity has no established
    # principal to exempt.
    #
    # A NON-EMPTY allowlist with no email claim must reject (not silently
    # provision email=None), or a no-email claim would be an accidental
    # allowlist bypass.
    domains = await ALLOWED_EMAIL_DOMAINS.get_uncached(db)
    if domains:
        if not email:
            raise OAuthDomainNotAllowedError(
                "OAuth identity has no email claim; cannot verify against the "
                "allowed_email_domains allowlist."
            )
        # An allowed domain only satisfies the allowlist if the email is
        # VERIFIED: otherwise a caller-controlled claim could assert an allowed
        # address, pass here, then have the email-match step below drop the
        # unverified email and provision anyway (bypassing the allowlist).
        if userinfo.get("email_verified") is not True:
            raise OAuthEmailUnverifiedError(
                "OAuth identity email is not verified; a verified email in an "
                "allowed domain is required when an allowlist is configured."
            )
        if not is_email_allowed(email, domains):
            raise OAuthDomainNotAllowedError(
                "OAuth identity email domain is not in the allowed_email_domains allowlist."
            )
    # Empty allowlist → is_email_allowed(email, []) returns True for any email,
    # so no additional check is needed; a no-email new user still provisions.

    # Step 2: Check email match (case-insensitive). Only honor email-match
    # auto-link when the IdP marked email verified: otherwise an attacker who
    # registers victim@example.com at a permissive IdP could inherit that local
    # GeoLens account. Unverified + colliding email refuses the login
    # entirely; unverified + no collision drops the email and falls through to
    # step 3.
    email_verified = userinfo.get("email_verified") is True
    if email and email_verified:
        # Held with the user name step 3 would create, before the lookup, so a
        # sign-up claiming either in another letter case is seen here.
        await lock_account_names(
            db, username=_generate_username(display_name, email), email=email
        )
        result = await db.execute(
            select(User).where(func.lower(User.email) == func.lower(email))
        )
        existing_user = result.scalar_one_or_none()
        if existing_user is not None:
            # The IdP vouches for the address, not for whoever created the
            # local row, so link only to a row whose address its owner
            # verified or an admin entered.
            if not existing_user.email_verified:
                raise OAuthAccountNotLinkableError(
                    "An account with this email exists but its address is not "
                    "verified, so this sign-in cannot be linked to it."
                )
            if not existing_user.is_active or existing_user.status != "active":
                raise OAuthAccountInactiveError(
                    "The account with this email is not active."
                )
            link = OAuthAccount(
                provider_id=provider.id,
                user_id=existing_user.id,
                subject=subject,
            )
            db.add(link)
            await db.flush()
            # The other return path yielding an EXISTING account, so it needs
            # the same reconciliation. A LOCAL account linked here still keeps
            # the roles its GeoLens admin gave it (the helper's own
            # preconditions).
            await _reconcile_mapped_role(db, provider, existing_user, groups)
            logger.info(
                "OAuth login: linked to existing user by email",
                provider=provider.slug,
                email=email,
                user_id=str(existing_user.id),
            )
            return existing_user
    elif email and not email_verified:
        # Refuse the login entirely if the unverified email collides with an
        # existing local user (closes the account-takeover path). If no
        # collision, drop the email so new-user creation does not claim it.
        result = await db.execute(
            select(User.id).where(func.lower(User.email) == func.lower(email))
        )
        if result.scalar_one_or_none() is not None:
            logger.warning(
                "OAuth login refused: unverified email collides with local user",
                provider=provider.slug,
                email=email,
            )
            raise OAuthEmailUnverifiedError(
                "Verify your email with your identity provider and try again. "
                "If you need help, contact an administrator."
            )
        logger.info(
            "OAuth login: email not verified by IdP, dropping email for new user",
            provider=provider.slug,
            email=email,
        )
        email = None

    # The self-serve-registration switch gates new-account creation too,
    # placed AFTER domain/email checks so a refusal here can't be used to
    # probe which gate an identity trips. Cache-bypass: reads committed state
    # so a just-disabled registration isn't overruled by a stale value.
    if not await REGISTRATION_ENABLED.get_uncached(db):
        raise OAuthRegistrationDisabledError(
            "Self-serve registration is disabled, so a new account cannot be "
            "created for this identity. An administrator must create the "
            "account first; signing in through this provider will then link to "
            "it."
        )

    # Step 3: Auto-create new user
    base_username = _generate_username(display_name, email)
    username = base_username

    for _ in range(5):
        await lock_account_names(db, username=username)
        result = await db.execute(
            select(User).where(func.lower(User.username) == func.lower(username))
        )
        if result.scalar_one_or_none() is None:
            break
        username = f"{base_username}_{secrets.token_hex(4)}"

    # Enterprise applies IdP group->role via _resolve_role(); community uses
    # default_role (defense in depth for rows whose group_role_mapping
    # predates the schema gate).
    if is_enterprise():
        role_name = _resolve_role(
            groups, provider.group_role_mapping, provider.default_role
        )
    else:
        role_name = provider.default_role

    new_user = User(
        username=username,
        email=email,
        password_hash=None,
        auth_provider="oauth",
        status="active",
        is_active=True,
        # Persists the IdP's assertion. Both halves of the AND are
        # load-bearing: no email means nothing verified.
        email_verified=email is not None and email_verified,
    )
    db.add(new_user)
    await db.flush()

    role_result = await db.execute(select(Role).where(Role.name == role_name))
    role = role_result.scalar_one_or_none()
    if role is None:
        # Fallback to viewer if configured role doesn't exist
        role_result = await db.execute(select(Role).where(Role.name == "viewer"))
        role = role_result.scalar_one()
    db.add(UserRole(user_id=new_user.id, role_id=role.id))

    link = OAuthAccount(
        provider_id=provider.id,
        user_id=new_user.id,
        subject=subject,
    )
    db.add(link)
    await db.flush()

    # Refresh to load relationships
    await db.refresh(new_user)

    logger.info(
        "OAuth login: created new user",
        provider=provider.slug,
        username=username,
        role=role_name,
    )
    return new_user
