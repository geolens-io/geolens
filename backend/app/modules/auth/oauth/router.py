"""OAuth/OIDC flow endpoints: login redirect, callback, and public provider list."""

import uuid
from urllib.parse import urlparse

import structlog
from authlib.integrations.httpx_client import AsyncOAuth2Client
from authlib.integrations.starlette_client import OAuth, OAuthError
from authlib.integrations.starlette_client.apps import StarletteOAuth2App
from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    status,
)
from fastapi.responses import RedirectResponse
from sqlalchemy import func
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db.read_snapshot import read_committed_session
from app.modules.auth.cookies import (
    AUTH_MODE_HEADER,
    clear_sso_exchange_cookie,
    issue_browser_session,
    read_sso_exchange_cookie,
    wants_cookie_auth,
)
from app.modules.auth.oauth.encryption import decrypt_secret
from app.modules.auth.oauth.schemas import OAuthProviderPublic, SsoExchangeRequest
from app.modules.auth.oauth.service import (
    _resolve_github_identity,
    get_provider_by_slug,
    is_azure_multitenant,
    validate_provider_server_endpoints,
    verify_azure_multitenant_issuer,
)
from app.modules.auth.oauth.sign_in_methods import get_public_providers
from app.modules.auth.oauth.sign_in_redirect import sso_sign_in_redirect
from app.modules.auth.schemas import TokenResponse
from app.modules.auth.service import SIGN_IN_NONCE_PATTERN, AuthService
from app.core.dependencies import get_client_ip, get_db
from app.core.persistent_config import (
    ACCESS_TOKEN_EXPIRE_MINUTES,
    REFRESH_TOKEN_EXPIRE_DAYS,
)
from app.core.public_urls import get_public_api_url, get_public_app_url
from app.platform.audit import AuditEvent, audit_emit
from app.platform.ratelimit import limiter
from app.standards.ogc.errors import ERROR_RESPONSES_AUTH

logger = structlog.stdlib.get_logger(__name__)

router = APIRouter(prefix="/auth/oauth", tags=["Auth"], responses=ERROR_RESPONSES_AUTH)


class _SSRFSafeOAuth2Client(AsyncOAuth2Client):
    """Authlib's HTTP client, with the transport decided here and not by a caller.

    The app class below installs the IP-pinning transport in
    ``_get_session``, which covers discovery and JWKS but NOT the token
    exchange or userinfo fetch (built via ``_get_oauth_client``) — the two
    requests carrying the client secret and access token. All four hooks
    construct ``self.client_cls``, so this is the single place that reaches
    every one of them.

    ``_get_oauth_client`` also merges the discovery document into the httpx
    client kwargs, so a document carrying a ``transport``/``mounts``/``proxy``/
    ``follow_redirects`` key would otherwise choose the transport security of
    the secret-carrying request. These are set here, AFTER that merge.
    """

    def __init__(self, *args, **kwargs):
        from app.platform.security import make_safe_httpx2_transport

        kwargs["transport"] = make_safe_httpx2_transport()
        # httpx consults a per-scheme mount before ``transport`` and builds
        # one from ``proxy``; both pin the transport (an empty ``mounts``
        # doesn't clear what ``proxy`` added). Passing a transport already
        # stops httpx reading env proxies, so operator proxy config is
        # unaffected.
        kwargs["mounts"] = {}
        kwargs["proxy"] = None
        # httpx's own default, pinned so it stays the default: nothing here
        # follows a redirect, so neither the client secret nor the access
        # token can cross an origin behind a 302.
        kwargs["follow_redirects"] = False
        super().__init__(*args, **kwargs)


# Endpoints authlib reads from a discovery document and then fetches:
# token_endpoint, userinfo_endpoint, jwks_uri, and authorization_endpoint
# (handed to the browser). A provider configured by discovery URL leaves the
# matching row columns empty, so validate_provider_server_endpoints never
# sees the address a request actually goes to. A key nothing fetches would
# refuse providers for no reason.
_DISCOVERY_ENDPOINT_KEYS = (
    "authorization_endpoint",
    "token_endpoint",
    "userinfo_endpoint",
    "jwks_uri",
)

_ENDPOINT_REFUSED_DETAIL = "OAuth provider endpoint is not permitted"


def _endpoint_refused(
    provider_slug: str,
    exc: Exception,
    *,
    endpoint: str | None = None,
    host: str | None = None,
) -> HTTPException:
    """Log the operator-facing detail and return the refusal for the caller to raise.

    One helper for both sources (provider row and discovery document), so
    they can't drift into different status codes/disclosure. The response
    names no host because these routes are unauthenticated; the operator log
    gets the provider, endpoint, and hostname.
    """
    logger.warning(
        "OAuth provider endpoint rejected",
        provider=provider_slug,
        endpoint=endpoint,
        host=host,
        error_type=type(exc).__name__,
    )
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail=_ENDPOINT_REFUSED_DETAIL,
    )


def _loggable_hostname(url: str) -> str | None:
    """The hostname for the operator log, or None when the URL will not parse.

    ``urlparse`` rejects a malformed authority with ValueError before
    validate_url_for_ssrf's own checks run, so parsing it again here unguarded
    would replace the sanitized 503 with an unhandled 500 on an
    unauthenticated route. None reads as unparseable in the log line.
    """
    try:
        return urlparse(url).hostname
    except ValueError:
        return None


async def _validate_discovery_endpoints(
    provider_slug: str, metadata: dict[str, object]
) -> None:
    """Refuse a discovery document that aims an OAuth request at a private address."""
    from app.platform.security import validate_url_for_ssrf

    for key in _DISCOVERY_ENDPOINT_KEYS:
        url = metadata.get(key)
        if not isinstance(url, str) or not url:
            continue
        try:
            await validate_url_for_ssrf(url)
        except ValueError as exc:
            # SSRFError/SSRFResolutionError are both ValueError, matching
            # the row-level check and the plain ValueError urlparse raises.
            raise _endpoint_refused(
                provider_slug, exc, endpoint=key, host=_loggable_hostname(url)
            ) from exc


class _SSRFSafeOAuth2App(StarletteOAuth2App):
    """Every Authlib session this app builds goes through the safe transport."""

    client_cls = _SSRFSafeOAuth2Client

    # One validation per app instance; build_oauth_client builds one per
    # request. Nothing rewrites the endpoints after they're read.
    _endpoints_validated = False

    async def load_server_metadata(self) -> dict:
        """Validate the endpoints the discovery document supplies, once.

        This is the policy half, deciding whether an address is one this
        deployment will talk to at all. The pinning transport on
        _SSRFSafeOAuth2Client is the enforcement half: it re-resolves at
        connect time, so a document that passes here and rebinds afterwards
        still reaches nothing internal.
        """
        metadata = await super().load_server_metadata()
        # Only a discovery document introduces an endpoint the row-level
        # check hasn't already resolved; without one, re-resolving here would
        # refuse a provider that check just passed.
        if self._server_metadata_url and not self._endpoints_validated:
            await _validate_discovery_endpoints(self.name, metadata)
            self._endpoints_validated = True
        return metadata

    async def authorize_redirect(
        self, request, redirect_uri=None, *, sign_in_nonce: str, **kwargs
    ) -> RedirectResponse:
        """authlib's redirect, keeping the starting tab's nonce in the flow's state."""
        rv = await self.create_authorization_url(redirect_uri, **kwargs)
        await self.save_authorize_data(
            request, redirect_uri=redirect_uri, sign_in_nonce=sign_in_nonce, **rv
        )
        return RedirectResponse(rv["url"], status_code=302)

    async def authorize_access_token(self, request, **kwargs):
        """authlib's token exchange; leaves the flow's nonce on ``request.state``.

        The state data is read first because authlib clears it.
        """
        state = request.query_params.get("state")
        state_data = (
            await self.framework.get_state_data(request.session, state)
            if state
            else None
        )
        token = await super().authorize_access_token(request, **kwargs)
        request.state.sso_sign_in_nonce = (state_data or {}).get("sign_in_nonce")
        return token


def _id_token_claims_options(
    provider_type: str, discovery_url: str | None
) -> dict | None:
    """id_token claim-validation overrides passed to ``authorize_access_token``.

    Azure multitenant authorities (/common/, /organizations/) publish a
    TEMPLATED issuer in their discovery document, but issued id_tokens carry
    the resolved per-tenant issuer. authlib's default pins ``iss`` by exact
    match and rejects every login; joserfc supports no callable validator, so
    for multitenant Microsoft this relaxes ``iss`` to required-but-unpinned.
    JWKS signature check and the PKCE + client_secret exchange still bind the
    token to Microsoft and this app.

    Tenant-specific Microsoft providers have a FIXED issuer authlib can and
    must pin, so they keep the default — relaxing them would drop
    cross-tenant ``iss`` isolation (geolens#303). Returns None otherwise.
    """
    if is_azure_multitenant(provider_type, discovery_url):
        return {"iss": {"essential": True}}
    return None


async def _oidc_identity_claims(client, provider, token) -> dict:
    """The sign-in's identity claims, from the ID token or, without one, UserInfo.

    A generic OIDC provider may return ``email_verified`` or the group claim
    only from UserInfo (Okta does, in the code flow). When the ID token lacks
    either, UserInfo fills only the missing keys, and only when its ``sub``
    matches the ID token's (OIDC Core 5.3.2). ``email_verified`` is kept only
    when it came with the same address as the merged ``email``. A failed
    fetch keeps the ID token's claims alone.
    """
    id_claims = token.get("userinfo")
    if id_claims is None:
        return dict(await client.userinfo(token=token))
    claims = dict(id_claims)
    wanted = {"email_verified", provider.group_claim} - {None, ""}
    if provider.provider_type != "oidc" or wanted <= claims.keys():
        return claims
    try:
        extra = await client.userinfo(token=token)
    except Exception as exc:  # broad: the ID token alone still identifies the user
        logger.warning(
            "OIDC UserInfo fetch failed; using ID token claims only",
            provider=provider.slug,
            error=type(exc).__name__,
        )
        return claims
    sub = claims.get("sub")
    if not isinstance(extra, dict) or not sub or extra.get("sub") != sub:
        logger.warning(
            "OIDC UserInfo ignored: no subject matching the ID token",
            provider=provider.slug,
        )
        return claims
    merged = {**extra, **claims}
    # Verification belongs to an address: a flag from one source never vouches
    # for the other source's email.
    email_src = claims if "email" in claims else extra
    verified_src = claims if "email_verified" in claims else extra
    if email_src is not verified_src:
        email = _casefold_email(email_src)
        if email is None or email != _casefold_email(verified_src):
            merged.pop("email_verified", None)
    return merged


def _casefold_email(claims: dict) -> str | None:
    email = claims.get("email")
    return email.casefold() if isinstance(email, str) else None


async def build_oauth_client(provider_slug: str, db: AsyncSession) -> tuple:
    """Build an authlib OAuth client for the given provider slug.

    Raises 404 if provider not found or not enabled.
    Returns (client, provider) tuple.
    """
    provider = await get_provider_by_slug(db, provider_slug)
    if provider is None or not provider.enabled:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="OAuth provider not found or not enabled",
        )
    # SAML rows share the table but have no OAuth endpoints to build a client
    # from; their sign-in entry point is the overlay's /auth/saml/{slug}/login.
    if provider.provider_type == "saml":
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="OAuth provider not found or not enabled",
        )

    # Validate every persisted endpoint before decrypting the client secret,
    # covering legacy rows and CRUD/config-import writes. This covers only the
    # four row columns; a discovery-URL provider is checked in
    # _SSRFSafeOAuth2App.load_server_metadata instead. Either way every
    # Authlib session then connects through the IP-pinning transport, closing
    # the DNS-rebinding gap between check and dispatch.
    try:
        await validate_provider_server_endpoints(provider)
    except ValueError as exc:
        raise _endpoint_refused(provider_slug, exc) from exc

    client_secret = decrypt_secret(provider.client_secret_encrypted)

    oauth = OAuth()

    register_kwargs: dict = {
        "client_cls": _SSRFSafeOAuth2App,
        "client_id": provider.client_id,
        "client_secret": client_secret,
        "client_kwargs": {
            "scope": provider.scopes,
            "code_challenge_method": "S256",
        },
    }

    if provider.discovery_url:
        register_kwargs["server_metadata_url"] = provider.discovery_url
    else:
        # Generic OIDC / GitHub without discovery -- explicit URLs. GitHub's
        # token endpoint takes the client credentials in the POST body.
        register_kwargs["authorize_url"] = provider.authorize_url
        register_kwargs["access_token_url"] = provider.token_url
        register_kwargs["userinfo_endpoint"] = provider.userinfo_url
        if provider.provider_type == "github":
            register_kwargs["client_kwargs"].update(
                {
                    "token_endpoint_auth_method": "client_secret_post",
                }
            )

    oauth.register(name=provider.slug, **register_kwargs)
    client = oauth.create_client(provider.slug)
    return client, provider


@router.get(
    "/{provider_slug}/login",
    response_class=RedirectResponse,
    summary="Start OAuth sign-in",
    dependencies=[Depends(read_committed_session)],
)
async def oauth_login(
    provider_slug: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    nonce: str = Query(
        pattern=SIGN_IN_NONCE_PATTERN,
        description="A random 256-bit value, base64url without padding, that "
        "the page starting this sign-in keeps. The callback hands it back, and "
        "the page completes only a sign-in carrying its own value.",
    ),
) -> RedirectResponse:
    """Redirect user to the IdP authorization URL with PKCE parameters.

    The redirect_uri is handed to the IdP, where an
    attacker-controlled origin (via ``X-Forwarded-Host``) would otherwise
    enable auth-code theft. We force explicit-config resolution by
    passing ``for_external_use=True``; falling back to the request-origin
    is refused.
    """
    client, _provider = await build_oauth_client(provider_slug, db)

    from app.core.public_urls import PublicUrlNotConfiguredError

    try:
        public_api_url = await get_public_api_url(
            db, request=request, for_external_use=True
        )
    except PublicUrlNotConfiguredError as exc:
        logger.error(
            "OAuth login refused: PUBLIC_APP_URL / PUBLIC_API_URL not configured",
            provider=provider_slug,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(exc),
        ) from exc
    redirect_uri = f"{public_api_url}/auth/oauth/{provider_slug}/callback"

    # A correlation_id minted at login-init links the matching callback audit
    # entry to it. Stored in the session keyed by provider slug, as authlib
    # stores PKCE `state`. Details carry only provider_slug + correlation_id:
    # no secrets, tokens, or email addresses.
    correlation_id = uuid.uuid4().hex[:12]
    request.session[f"_oauth_correlation_{provider_slug}"] = correlation_id

    await audit_emit(
        db,
        AuditEvent(
            user_id=None,
            action="oauth.login.init",
            resource_type="oauth_provider",
            details={"provider_slug": provider_slug, "correlation_id": correlation_id},
            ip_address=get_client_ip(request),
        ),
    )
    try:
        await db.commit()
    except Exception:  # broad: defensive log-and-continue — an audit/rollback write must never break the OAuth redirect flow
        logger.exception(
            "Failed to commit oauth.login.init audit row; continuing",
            provider=provider_slug,
            correlation_id=correlation_id,
        )

    return await client.authorize_redirect(request, redirect_uri, sign_in_nonce=nonce)


@router.get(
    "/{provider_slug}/callback",
    response_class=Response,
    summary="Finish OAuth sign-in",
    dependencies=[Depends(read_committed_session)],
)
async def oauth_callback(
    provider_slug: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Handle IdP callback: exchange code, find/create user, redirect to frontend.

    The frontend redirect carries a one-time sign-in code, or on a
    cross-origin deployment the tokens, in the URL fragment. Without
    explicit-config resolution, an attacker controlling ``X-Forwarded-Host``
    could steer the post-callback redirect to attacker.com and capture them.
    Force explicit-config resolution by passing ``for_external_use=True``.
    """
    from app.modules.auth.oauth.service import find_or_create_oauth_user
    from app.core.public_urls import PublicUrlNotConfiguredError

    # Compute frontend URL before try block (needed in except for error redirect)
    try:
        frontend_url = await get_public_app_url(
            db, request=request, for_external_use=True
        )
    except PublicUrlNotConfiguredError as exc:
        logger.error(
            "OAuth callback refused: PUBLIC_APP_URL / PUBLIC_API_URL not configured",
            provider=provider_slug,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(exc),
        ) from exc

    # Read back login-init's correlation_id so every callback audit entry
    # shares it; falls back to a fresh id (e.g. cross-process restart).
    # Details never carry secrets/tokens/email.
    correlation_id: str = (
        request.session.get(f"_oauth_correlation_{provider_slug}")
        or uuid.uuid4().hex[:12]
    )

    try:
        client, provider = await build_oauth_client(provider_slug, db)

        # Azure multitenant authorities advertise a templated issuer, so the
        # id_token iss check is relaxed there only (see
        # _id_token_claims_options).
        authorize_kwargs: dict = {}
        claims_options = _id_token_claims_options(
            provider.provider_type, provider.discovery_url
        )
        if claims_options is not None:
            authorize_kwargs["claims_options"] = claims_options
        token = await client.authorize_access_token(request, **authorize_kwargs)

        # GitHub is plain OAuth2 (not OIDC), with no id_token/userinfo endpoint
        # authlib knows automatically; resolve primary+verified email via
        # /user/emails instead.
        if provider.provider_type == "github":
            # The provider's configured user endpoint, so GitHub Enterprise
            # resolves identity against its own API, not api.github.com.
            userinfo = await _resolve_github_identity(
                dict(token), userinfo_url=provider.userinfo_url
            )
        else:
            userinfo = await _oidc_identity_claims(client, provider, token)

        # Azure multitenant: the templated-issuer pin was relaxed at parse
        # time, so re-assert the resolved per-tenant issuer before the identity
        # is trusted.
        verify_azure_multitenant_issuer(
            provider.provider_type, provider.discovery_url, userinfo
        )

        user = await find_or_create_oauth_user(db, provider, userinfo, dict(token))

        user.last_login_at = func.now()

        sign_in_nonce = getattr(request.state, "sso_sign_in_nonce", None)
        if not sign_in_nonce:
            raise ValueError("OAuth state carries no sign-in nonce")
        redirect = await sso_sign_in_redirect(
            db, request, user, frontend_url=frontend_url, sign_in_nonce=sign_in_nonce
        )

        # Success audit entry before the commit, in the same transaction.
        # Details carry no secrets, tokens, or email.
        await audit_emit(
            db,
            AuditEvent(
                user_id=user.id,
                action="oauth.login.success",
                resource_type="oauth_provider",
                details={
                    "provider_slug": provider_slug,
                    "correlation_id": correlation_id,
                    "outcome": "success",
                },
                ip_address=get_client_ip(request),
            ),
        )
        await db.commit()
        return redirect

    except HTTPException:
        raise  # Let 404s from build_oauth_client pass through
    except Exception as exc:  # broad: OAuth provider can return arbitrary errors; map to redirect with correlation_id
        # Refusals logged by name rather than the generic "OAuth callback
        # failed" below, each with the error code the sign-in page shows. The
        # log records provider slug and correlation_id only, never the
        # attempted email or subject.
        from app.modules.auth.oauth.service import (
            OAuthAccountInactiveError,
            OAuthAccountNotLinkableError,
            OAuthDomainNotAllowedError,
            OAuthEmailUnverifiedError,
            OAuthRegistrationDisabledError,
            OAuthSubjectMissingError,
        )

        named_refusals: tuple[tuple[type[Exception], str, str], ...] = (
            (
                OAuthEmailUnverifiedError,
                "email_not_verified",
                "OAuth callback refused: unverified email collision",
            ),
            (
                OAuthDomainNotAllowedError,
                "domain_not_allowed",
                "OAuth callback refused: email domain not in allowlist",
            ),
            (
                OAuthRegistrationDisabledError,
                "registration_disabled",
                "OAuth callback refused: self-serve registration is disabled",
            ),
            (
                OAuthAccountNotLinkableError,
                "account_not_linkable",
                "OAuth callback refused: matching account's email is unverified",
            ),
            (
                OAuthAccountInactiveError,
                "account_inactive",
                "OAuth callback refused: account is not active",
            ),
            (
                OAuthSubjectMissingError,
                "oauth_failed",
                "OAuth callback refused: identity provider sent no subject",
            ),
        )
        for refusal_type, outcome, log_message in named_refusals:
            if not isinstance(exc, refusal_type):
                continue
            logger.warning(
                log_message,
                provider=provider_slug,
                correlation_id=correlation_id,
            )
            # Emit failure audit entry; commit in its own try/except
            # so a commit error is logged and does not mask the redirect.
            await audit_emit(
                db,
                AuditEvent(
                    user_id=None,
                    action="oauth.login.failure",
                    resource_type="oauth_provider",
                    details={
                        "provider_slug": provider_slug,
                        "correlation_id": correlation_id,
                        "outcome": outcome,
                    },
                    ip_address=get_client_ip(request),
                ),
            )
            try:
                await db.commit()
            except Exception:  # broad: defensive log-and-continue — an audit/rollback write must never break the OAuth redirect flow
                logger.exception(
                    "Failed to commit oauth.login.failure audit row; continuing",
                    provider=provider_slug,
                    correlation_id=correlation_id,
                )
            error_url = (
                f"{frontend_url}/oauth/callback"
                f"#error={outcome}&correlation_id={correlation_id}"
            )
            # Same Referrer-Policy override as success path
            return RedirectResponse(
                url=error_url,
                status_code=302,
                headers={"Referrer-Policy": "no-referrer"},
            )
        # The person declined at the provider, or the provider refused them.
        denied = isinstance(exc, OAuthError) and exc.error == "access_denied"
        failure = "access_denied" if denied else "oauth_failed"
        logger.exception(
            "OAuth callback failed",
            provider=provider_slug,
            correlation_id=correlation_id,
        )
        # Discard any partial JIT side effects (flushed User/OAuthAccount/
        # refresh token) before writing the audit row, so ONLY the
        # failure-audit row reaches the DB.
        try:
            await db.rollback()
        except Exception:  # broad: defensive log-and-continue — an audit/rollback write must never break the OAuth redirect flow
            logger.exception(
                "Failed to roll back DB after generic OAuth error; continuing",
                provider=provider_slug,
                correlation_id=correlation_id,
            )
        await audit_emit(
            db,
            AuditEvent(
                user_id=None,
                action="oauth.login.failure",
                resource_type="oauth_provider",
                details={
                    "provider_slug": provider_slug,
                    "correlation_id": correlation_id,
                    "outcome": failure,
                },
                ip_address=get_client_ip(request),
            ),
        )
        try:
            await db.commit()
        except Exception:  # broad: defensive log-and-continue — an audit/rollback write must never break the OAuth redirect flow
            logger.exception(
                "Failed to commit oauth.login.failure audit row; continuing",
                provider=provider_slug,
                correlation_id=correlation_id,
            )
        error_url = f"{frontend_url}/oauth/callback#error={failure}&correlation_id={correlation_id}"
        # Same Referrer-Policy override as success path
        return RedirectResponse(
            url=error_url,
            status_code=302,
            headers={"Referrer-Policy": "no-referrer"},
        )


_INVALID_EXCHANGE_DETAIL = "Invalid or expired sign-in code"


@router.post(
    "/exchange",
    response_model=TokenResponse,
    include_in_schema=False,
    summary="Exchange a sign-in code for a session",
)
@router.post(
    "/exchange/",
    response_model=TokenResponse,
    summary="Exchange a sign-in code for a session",
)
@limiter.limit("30/minute")
async def exchange_sign_in_code(
    request: Request,
    response: Response,
    body: SsoExchangeRequest,
    db: AsyncSession = Depends(get_db),
    auth_mode: str | None = Header(
        default=None,
        alias=AUTH_MODE_HEADER,
        description="Must be `cookie`: this call only establishes a browser "
        "cookie session.",
    ),
) -> TokenResponse:
    """Exchange a single sign-on code for a browser session.

    When the SPA shares the API's origin, an OAuth or SAML callback redirects
    with a one-time code in the URL fragment instead of setting the refresh
    cookie. The sign-in page posts that code here, and the response sets the
    httpOnly refresh cookie and its CSRF cookie the way ``/auth/login`` does
    in cookie mode, with a null ``refresh_token`` in the body.

    A code is valid once, for two minutes, only from the browser the
    callback redirected, and only with the nonce the page started the sign-in
    with. Every refusal is the same 401.
    """
    if not wants_cookie_auth(request):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{AUTH_MODE_HEADER}: cookie is required",
        )
    binding = read_sso_exchange_cookie(request, body.code)
    if not binding:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=_INVALID_EXCHANGE_DETAIL,
        )
    expire_minutes = await ACCESS_TOKEN_EXPIRE_MINUTES.get(db)
    expire_days = await REFRESH_TOKEN_EXPIRE_DAYS.get(db)
    try:
        access_token, refresh_token = await AuthService(db).redeem_sso_sign_in(
            body.code,
            binding,
            body.nonce,
            expire_minutes=expire_minutes,
            expire_days=expire_days,
        )
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=_INVALID_EXCHANGE_DETAIL,
        )
    issue_browser_session(response, request, refresh_token, expire_days)
    clear_sso_exchange_cookie(response, request, body.code)
    return TokenResponse(
        access_token=access_token,
        refresh_token=None,
        expires_in=expire_minutes * 60,
    )


# Trailing slash is canonical (in OpenAPI); the no-slash form is a hidden alias
# because api/main.py sets redirect_slashes=False.
@router.get(
    "/providers",
    response_model=list[OAuthProviderPublic],
    include_in_schema=False,
    summary="List sign-in providers",
)
@router.get(
    "/providers/",
    response_model=list[OAuthProviderPublic],
    summary="List sign-in providers",
)
async def list_public_providers(
    db: AsyncSession = Depends(get_db),
) -> list[OAuthProviderPublic]:
    """Return the list of enabled OAuth providers for the login page."""
    return [
        OAuthProviderPublic.model_validate(p) for p in await get_public_providers(db)
    ]
