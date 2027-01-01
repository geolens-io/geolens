"""An SSO callback hands the SPA a one-time code; only its exchange sets the session cookie."""

import asyncio
import base64
import hashlib
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from http.cookies import SimpleCookie
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import httpx2
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm
from sqlalchemy import select, update

from app.modules.auth.cookies import sso_exchange_cookie_name
from app.modules.auth.models import RefreshToken, User
from app.modules.auth.oauth.models import OAuthAccount, OAuthProvider
from app.modules.auth.oauth.schemas import OAuthProviderCreate
from app.modules.auth.oauth.service import create_provider
from app.modules.auth.service import AuthService
from app.platform import security
from tests.factories import create_user

COOKIE_MODE = {"X-GeoLens-Auth-Mode": "cookie"}
PASSWORD = "TestPass1234!"


class Browser:
    """One browser's cookie jar.

    The app sets cookie paths under its ``/api`` root path while the test
    client calls the unmounted routes, so httpx would never send them back.
    Every route used here sits under every such path, so one flat jar is what
    the browser would send.
    """

    def __init__(self, client):
        self.client = client
        self.jar: dict[str, str] = {}
        self.nonces: dict[str, str] = {}

    async def request(self, method: str, path: str, *, headers=None, **kwargs):
        sent = dict(headers or {})
        if self.jar:
            sent["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.jar.items())
        self.client.cookies.clear()
        response = await self.client.request(method, path, headers=sent, **kwargs)
        for header in response.headers.get_list("set-cookie"):
            for name, morsel in SimpleCookie(header).items():
                if morsel["max-age"] == "0" or not morsel.value:
                    self.jar.pop(name, None)
                else:
                    self.jar[name] = morsel.value
        return response

    async def sso_callback(self, user_id: uuid.UUID, nonce: str | None = None):
        """Start sign-in with *nonce* and complete an IdP round-trip as *user_id*.

        A real app keeps the flow's state in the signed session; only the
        IdP's token response is stubbed.
        """
        nonce = nonce or secrets.token_urlsafe(32)
        provider = MagicMock(provider_type="oidc", discovery_url=None)

        async def resolve_user(db, *_args):
            query = select(User).where(User.id == user_id)
            return (await db.execute(query)).scalar_one()

        with (
            patch(
                "app.modules.auth.oauth.router.build_oauth_client",
                AsyncMock(side_effect=lambda *_: (_idp_app(), provider)),
            ),
            patch(
                "app.modules.auth.oauth.service.find_or_create_oauth_user",
                side_effect=resolve_user,
            ),
        ):
            started = await self.request(
                "GET", f"/auth/oauth/sso/login?nonce={nonce}", follow_redirects=False
            )
            assert started.status_code == 302, started.text
            state = parse_qs(urlsplit(started.headers["location"]).query)["state"][0]
            response = await self.request(
                "GET",
                f"/auth/oauth/sso/callback?code=idp-code&state={state}",
                follow_redirects=False,
            )
        fragment = parse_qs(urlsplit(response.headers.get("location", "")).fragment)
        if "code" in fragment:
            self.nonces[fragment["code"][0]] = nonce
        return response

    async def exchange(self, code: str, headers=COOKIE_MODE, nonce: str | None = None):
        body = {"code": code, "nonce": nonce or self.nonces.get(code, "n" * 43)}
        return await self.request(
            "POST", "/auth/oauth/exchange/", json=body, headers=headers
        )

    async def refresh(self):
        headers = {**COOKIE_MODE, "X-CSRF-Token": self.jar.get("geolens_csrf", "")}
        return await self.request("POST", "/auth/refresh/", headers=headers)


def _idp_app():
    from authlib.integrations.starlette_client import OAuth

    from app.modules.auth.oauth.router import _SSRFSafeOAuth2App

    oauth = OAuth()
    oauth.register(
        name="sso",
        client_cls=_SSRFSafeOAuth2App,
        client_id="client",
        client_secret="secret",
        authorize_url="https://idp.example/authorize",
        access_token_url="https://idp.example/token",
        client_kwargs={"scope": "openid email", "code_challenge_method": "S256"},
    )
    app = oauth.create_client("sso")
    app.fetch_access_token = AsyncMock(
        return_value={
            "access_token": "idp",
            "token_type": "bearer",
            "userinfo": {"sub": "s"},
        }
    )
    return app


def _pin_public_urls(monkeypatch, app_url: str, api_url: str) -> None:
    """Pin the URLs the callback resolves, whatever other tests left configured."""
    import app.modules.auth.oauth.router as oauth_router
    import app.modules.auth.oauth.sign_in_redirect as sign_in_redirect

    monkeypatch.setattr(
        oauth_router, "get_public_app_url", AsyncMock(return_value=app_url)
    )
    monkeypatch.setattr(
        oauth_router, "get_public_api_url", AsyncMock(return_value=api_url)
    )
    monkeypatch.setattr(
        sign_in_redirect, "get_public_api_url", AsyncMock(return_value=api_url)
    )


@pytest.fixture
def same_origin_urls(monkeypatch):
    _pin_public_urls(monkeypatch, "http://test", "http://test/api")


@pytest.fixture
async def browser(client):
    client.cookies.clear()
    return Browser(client)


async def _viewer(client, admin_auth_header) -> uuid.UUID:
    headers, _ = await create_user(client, admin_auth_header, "viewer")
    return _subject(headers["Authorization"].removeprefix("Bearer "))


@pytest.fixture
async def viewer_id(client, admin_auth_header) -> uuid.UUID:
    return await _viewer(client, admin_auth_header)


def _code(response) -> str:
    assert response.status_code == 302, response.text
    fragment = parse_qs(urlsplit(response.headers["location"]).fragment)
    assert set(fragment) == {"code", "nonce"}, fragment
    return fragment["code"][0]


def _subject(access_token: str) -> uuid.UUID:
    payload = jwt.decode(access_token, options={"verify_signature": False})
    return uuid.UUID(payload["sub"])


@pytest.mark.anyio
async def test_callback_redirects_with_a_code_and_no_session_cookie(
    browser, viewer_id, same_origin_urls
):
    nonce = secrets.token_urlsafe(32)
    response = await browser.sso_callback(viewer_id, nonce)

    assert response.headers["referrer-policy"] == "no-referrer"
    code = _code(response)
    assert parse_qs(urlsplit(response.headers["location"]).fragment)["nonce"] == [nonce]
    assert len(code) == 43
    set_cookies = response.headers.get_list("set-cookie")
    assert not any(
        c.startswith(("geolens_refresh=", "geolens_csrf=")) for c in set_cookies
    )
    name = sso_exchange_cookie_name(code)
    [binding] = [c for c in set_cookies if c.startswith(f"{name}=")]
    attributes = {part.strip().lower() for part in binding.split(";")}
    assert {"httponly", "samesite=lax", "max-age=120"} <= attributes
    assert "path=/api/auth/oauth/exchange" in attributes


@pytest.mark.anyio
async def test_exchange_sets_the_session_cookie_once(
    browser, viewer_id, same_origin_urls
):
    code = _code(await browser.sso_callback(viewer_id))

    response = await browser.exchange(code)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["refresh_token"] is None
    assert _subject(body["access_token"]) == viewer_id
    assert {"geolens_refresh", "geolens_csrf"} <= set(browser.jar)
    assert sso_exchange_cookie_name(code) not in browser.jar

    assert (await browser.exchange(code)).status_code == 401
    refreshed = await browser.refresh()
    assert refreshed.status_code == 200, refreshed.text
    assert _subject(refreshed.json()["access_token"]) == viewer_id


@pytest.mark.anyio
async def test_two_pending_sign_ins_in_one_browser_both_redeem(
    browser, client, admin_auth_header, viewer_id, same_origin_urls
):
    first = _code(await browser.sso_callback(viewer_id))
    other_id = await _viewer(client, admin_auth_header)
    second = _code(await browser.sso_callback(other_id))

    first_session = await browser.exchange(first)
    assert first_session.status_code == 200, first_session.text
    assert _subject(first_session.json()["access_token"]) == viewer_id
    second_session = await browser.exchange(second)
    assert second_session.status_code == 200, second_session.text
    assert _subject(second_session.json()["access_token"]) == other_id


@pytest.mark.anyio
async def test_concurrent_exchanges_redeem_one_code_once(
    browser, viewer_id, same_origin_urls
):
    code = _code(await browser.sso_callback(viewer_id))

    results = await asyncio.gather(*(browser.exchange(code) for _ in range(3)))

    assert sorted(r.status_code for r in results) == [200, 401, 401]


@pytest.mark.anyio
async def test_expired_code_is_refused(
    browser, test_db_session, viewer_id, same_origin_urls
):
    code = _code(await browser.sso_callback(viewer_id))
    await test_db_session.execute(
        update(RefreshToken)
        .where(
            RefreshToken.user_id == viewer_id,
            RefreshToken.token_hash.startswith("sso-exchange:"),
        )
        .values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
    )
    await test_db_session.commit()

    assert (await browser.exchange(code)).status_code == 401


@pytest.mark.anyio
async def test_staging_sweeps_expired_staged_sign_ins(
    browser, test_db_session, viewer_id, same_origin_urls
):
    _code(await browser.sso_callback(viewer_id))
    staged = (
        RefreshToken.user_id == viewer_id,
        RefreshToken.token_hash.startswith("sso-exchange:"),
    )
    await test_db_session.execute(
        update(RefreshToken)
        .where(*staged)
        .values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
    )
    await test_db_session.commit()

    _code(await Browser(browser.client).sso_callback(viewer_id))

    rows = (
        await test_db_session.execute(select(RefreshToken.expires_at).where(*staged))
    ).scalars()
    assert [expires_at > datetime.now(UTC) for expires_at in rows] == [True]


@pytest.mark.anyio
async def test_code_is_bound_to_the_browser_the_callback_redirected(
    client, admin_auth_header, viewer_id, same_origin_urls
):
    own, other = Browser(client), Browser(client)
    own_code = _code(await own.sso_callback(viewer_id))
    other_code = _code(
        await other.sso_callback(await _viewer(client, admin_auth_header))
    )

    assert (await other.exchange(own_code)).status_code == 401
    assert (await own.exchange(other_code)).status_code == 401
    assert (await Browser(client).exchange(own_code)).status_code == 401

    # A refused pairing spends neither code.
    response = await own.exchange(own_code)
    assert response.status_code == 200, response.text
    assert _subject(response.json()["access_token"]) == viewer_id
    assert (await other.exchange(other_code)).status_code == 200


@pytest.mark.anyio
async def test_exchange_refuses_a_request_a_cross_site_page_could_send(
    browser, viewer_id, same_origin_urls
):
    code = _code(await browser.sso_callback(viewer_id))
    name = sso_exchange_cookie_name(code)
    nonce = browser.jar[name]

    assert (await browser.exchange(code, headers={})).status_code == 400
    # A sibling host can add a parent-domain cookie of the same name but never
    # remove this host's, so a duplicate is refused.
    browser.jar.clear()
    duplicated = {
        **COOKIE_MODE,
        "Cookie": f"{name}=x; {name}={nonce}",
    }
    assert (await browser.exchange(code, headers=duplicated)).status_code == 401

    browser.jar[name] = nonce
    assert (await browser.exchange(code)).status_code == 200


@pytest.mark.anyio
async def test_code_and_refresh_token_are_not_interchangeable(
    browser, viewer_id, same_origin_urls
):
    code = _code(await browser.sso_callback(viewer_id))
    nonce = browser.jar[sso_exchange_cookie_name(code)]

    for candidate in (code, f"{code}.{nonce}", f"sso-exchange:{code}.{nonce}"):
        response = await browser.request(
            "POST", "/auth/refresh/", json={"refresh_token": candidate}
        )
        assert response.status_code == 401

    assert (await browser.exchange(code)).status_code == 200
    refresh_token = browser.jar["geolens_refresh"]
    browser.jar[sso_exchange_cookie_name(refresh_token)] = nonce
    assert (await browser.exchange(refresh_token)).status_code == 401


@pytest.mark.anyio
async def test_logout_everywhere_before_the_exchange_voids_the_code(
    browser, test_db_session, viewer_id, same_origin_urls
):
    code = _code(await browser.sso_callback(viewer_id))

    await AuthService(test_db_session).revoke_all_tokens(viewer_id)

    assert (await browser.exchange(code)).status_code == 401


@pytest.mark.anyio
async def test_a_refresh_landing_after_the_callback_does_not_win(
    browser, client, test_db_session, admin_auth_header, viewer_id, same_origin_urls
):
    """The previous session's refresh lands after the redirect, before the exchange."""
    previous_id = await _viewer(client, admin_auth_header)
    previous_username = (
        await test_db_session.execute(
            select(User.username).where(User.id == previous_id)
        )
    ).scalar_one()
    signed_in = await browser.request(
        "POST",
        "/auth/login",
        data={"username": previous_username, "password": PASSWORD},
        headers=COOKIE_MODE,
    )
    assert signed_in.status_code == 200, signed_in.text
    # The tab that will refresh read the CSRF cookie before the redirect.
    late_refresh_headers = {**COOKIE_MODE, "X-CSRF-Token": browser.jar["geolens_csrf"]}

    code = _code(await browser.sso_callback(viewer_id))
    late = await browser.request("POST", "/auth/refresh/", headers=late_refresh_headers)
    assert late.status_code == 200, late.text
    assert _subject(late.json()["access_token"]) == previous_id
    assert (await browser.exchange(code)).status_code == 200

    next_refresh = await browser.refresh()
    assert next_refresh.status_code == 200, next_refresh.text
    assert _subject(next_refresh.json()["access_token"]) == viewer_id


@pytest.mark.anyio
async def test_cross_origin_spa_still_receives_fragment_tokens(
    browser, viewer_id, monkeypatch
):
    _pin_public_urls(monkeypatch, "http://app.test", "http://api.test/api")

    nonce = secrets.token_urlsafe(32)
    response = await browser.sso_callback(viewer_id, nonce)

    location = urlsplit(response.headers["location"])
    assert location.netloc == "app.test"
    fragment = parse_qs(location.fragment)
    assert {"token", "refresh_token", "expires_in", "nonce"} == set(fragment)
    assert fragment["nonce"] == [nonce]
    assert not any(
        c.startswith("geolens_") for c in response.headers.get_list("set-cookie")
    )


@pytest.mark.anyio
@pytest.mark.parametrize("query", ["", "?nonce=", "?nonce=short", f"?nonce={'!' * 43}"])
async def test_sign_in_cannot_start_without_a_nonce(browser, same_origin_urls, query):
    with patch(
        "app.modules.auth.oauth.router.build_oauth_client",
        AsyncMock(side_effect=lambda *_: (_idp_app(), MagicMock())),
    ):
        response = await browser.request(
            "GET", f"/auth/oauth/sso/login{query}", follow_redirects=False
        )
    assert response.status_code == 422


@pytest.mark.anyio
async def test_exchange_needs_the_nonce_the_sign_in_started_with(
    browser, viewer_id, same_origin_urls
):
    code = _code(await browser.sso_callback(viewer_id))

    wrong = await browser.exchange(code, nonce=secrets.token_urlsafe(32))
    assert wrong.status_code == 401
    assert (await browser.exchange(code)).status_code == 200


@pytest.mark.anyio
async def test_a_code_from_another_browser_redeems_nothing_in_this_tab(
    client, admin_auth_header, viewer_id, same_origin_urls
):
    """Another account's code and binding cookie, presented with this tab's nonce."""
    other, own = Browser(client), Browser(client)
    other_code = _code(
        await other.sso_callback(await _viewer(client, admin_auth_header))
    )
    own_nonce = secrets.token_urlsafe(32)
    _code(await own.sso_callback(viewer_id, own_nonce))
    binding = sso_exchange_cookie_name(other_code)
    own.jar[binding] = other.jar[binding]

    assert (await own.exchange(other_code, nonce=own_nonce)).status_code == 401


@pytest.mark.anyio
@pytest.mark.parametrize("nonce", ["", "short", "!" * 43])
async def test_the_sign_in_redirect_refuses_a_malformed_nonce(nonce):
    from app.modules.auth.oauth.sign_in_redirect import sso_sign_in_redirect

    with pytest.raises(ValueError):
        await sso_sign_in_redirect(
            MagicMock(),
            MagicMock(),
            MagicMock(),
            frontend_url="http://test",
            sign_in_nonce=nonce,
        )


class GitHubStandIn:
    """An in-process GitHub: authorize, token, user and emails endpoints.

    It answers below both HTTP clients the callback uses, so the app's own
    token exchange and identity lookup run. Like GitHub it refuses a wrong
    client secret, PKCE verifier or redirect URI, a spent code, and an API
    call without the token it issued.
    """

    BASE = "https://github.example"

    def __init__(self):
        self.client_id = secrets.token_hex(10)
        self.client_secret = secrets.token_urlsafe(32)
        self.user_id = secrets.randbelow(10**9) + 1
        self.email = f"octo-{secrets.token_hex(6)}@example.com"
        self.requests: list[str] = []
        self._grants: dict[str, dict[str, str]] = {}
        self._access_tokens: set[str] = set()

    def authorize(self, url: str) -> str:
        """Approve the sign-in *url* asks for; return the callback's query string."""
        assert url.startswith(f"{self.BASE}/login/oauth/authorize?"), url
        query = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        assert query["client_id"] == self.client_id
        assert query["code_challenge_method"] == "S256"
        code = secrets.token_urlsafe(16)
        self._grants[code] = query
        return urlencode({"code": code, "state": query["state"]})

    def respond(self, request) -> tuple[int, object]:
        self.requests.append(f"{request.method} {request.url}")
        route = (request.method, str(request.url).removeprefix(self.BASE))
        if route == ("POST", "/login/oauth/access_token"):
            return self._token(parse_qs(request.content.decode()))
        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        if scheme != "Bearer" or token not in self._access_tokens:
            return 401, {"message": "Bad credentials"}
        if route == ("GET", "/api/v3/user"):
            return 200, {"id": self.user_id, "login": "octo", "email": None}
        if route == ("GET", "/api/v3/user/emails"):
            other = f"other-{self.email}"
            return 200, [
                {"email": other, "primary": False, "verified": True},
                {"email": self.email, "primary": True, "verified": True},
            ]
        return 404, {"message": "Not Found"}

    def _token(self, form: dict[str, list[str]]) -> tuple[int, object]:
        sent = {k: v[0] for k, v in form.items()}
        grant = self._grants.pop(sent.get("code", ""), None)
        digest = hashlib.sha256(sent.get("code_verifier", "").encode()).digest()
        challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
        if (
            grant is None
            or sent.get("client_id") != self.client_id
            or sent.get("client_secret") != self.client_secret
            or sent.get("redirect_uri") != grant["redirect_uri"]
            or challenge != grant["code_challenge"]
        ):
            return 400, {"error": "bad_verification_code"}
        token = secrets.token_urlsafe(32)
        self._access_tokens.add(token)
        return 200, {"access_token": token, "token_type": "bearer"}


def _answer_outbound_requests(monkeypatch, respond) -> None:
    """Answer the app's outbound sign-in requests with *respond*.

    A stand-in's hostname doesn't resolve, so the address check on the provider
    is stubbed too; ``test_oauth_destination_security.py`` covers that check.
    """
    from app.modules.auth.oauth import service as oauth_service

    def transport(http):
        def handle(request):
            status, body = respond(request)
            return http.Response(status, json=body)

        return http.MockTransport(handle)

    monkeypatch.setattr(
        security, "make_safe_httpx2_transport", lambda: transport(httpx2)
    )
    monkeypatch.setattr(security, "make_safe_transport", lambda: transport(httpx))
    monkeypatch.setattr(security, "validate_url_for_ssrf", AsyncMock())
    monkeypatch.setattr(
        oauth_service.REGISTRATION_ENABLED,
        "get_uncached",
        AsyncMock(return_value=True),
    )


@pytest.fixture
def github(monkeypatch) -> GitHubStandIn:
    idp = GitHubStandIn()
    _answer_outbound_requests(monkeypatch, idp.respond)
    return idp


async def _github_provider(db, idp: GitHubStandIn) -> OAuthProvider:
    provider = await create_provider(
        db,
        OAuthProviderCreate(
            slug=f"github-{uuid.uuid4().hex[:8]}",
            display_name="GitHub",
            provider_type="github",
            client_id=idp.client_id,
            client_secret=idp.client_secret,
            authorize_url=f"{idp.BASE}/login/oauth/authorize",
            token_url=f"{idp.BASE}/login/oauth/access_token",
            userinfo_url=f"{idp.BASE}/api/v3/user",
        ),
    )
    await db.commit()
    return provider


async def _start_github(browser, idp, slug: str, nonce: str) -> str:
    """Start sign-in and approve it at GitHub; return the callback path."""
    started = await browser.request(
        "GET", f"/auth/oauth/{slug}/login?nonce={nonce}", follow_redirects=False
    )
    assert started.status_code == 302, started.text
    query = idp.authorize(started.headers["location"])
    return f"/auth/oauth/{slug}/callback?{query}"


async def _github_sign_in(browser, idp, slug: str) -> uuid.UUID:
    """Sign in through *slug* up to the session cookie; return the user's id."""
    nonce = secrets.token_urlsafe(32)
    callback = await _start_github(browser, idp, slug, nonce)
    code = _code(await browser.request("GET", callback, follow_redirects=False))
    session = await browser.exchange(code, nonce=nonce)
    assert session.status_code == 200, session.text
    assert {"geolens_refresh", "geolens_csrf"} <= set(browser.jar)
    return _subject(session.json()["access_token"])


async def _rows(db, model, *where) -> list[dict]:
    """Every stored column of the matching rows, read past the session's cache."""
    table = model.__table__
    result = await db.execute(select(table).where(*where).order_by(table.c.id))
    return [dict(row) for row in result.mappings()]


@pytest.mark.anyio
async def test_github_sign_in_creates_one_linked_user_and_a_session(
    browser, github, test_db_session, same_origin_urls
):
    provider = await _github_provider(test_db_session, github)

    user_id = await _github_sign_in(browser, github, provider.slug)

    assert github.requests == [
        f"POST {github.BASE}/login/oauth/access_token",
        f"GET {github.BASE}/api/v3/user",
        f"GET {github.BASE}/api/v3/user/emails",
    ]
    [user] = await _rows(test_db_session, User, User.email == github.email)
    assert user["id"] == user_id
    assert user["auth_provider"] == "oauth"
    links = await _rows(
        test_db_session, OAuthAccount, OAuthAccount.provider_id == provider.id
    )
    assert [(link["user_id"], link["subject"]) for link in links] == [
        (user_id, str(github.user_id))
    ]
    refreshed = await browser.refresh()
    assert refreshed.status_code == 200, refreshed.text
    assert _subject(refreshed.json()["access_token"]) == user_id

    again = await _github_sign_in(Browser(browser.client), github, provider.slug)

    assert again == user_id
    assert links == await _rows(
        test_db_session, OAuthAccount, OAuthAccount.provider_id == provider.id
    )


@pytest.mark.anyio
async def test_github_callback_is_refused_in_a_browser_that_did_not_start_it(
    client, github, test_db_session, same_origin_urls
):
    provider = await _github_provider(test_db_session, github)
    own, other = Browser(client), Browser(client)
    callback = await _start_github(
        own, github, provider.slug, secrets.token_urlsafe(32)
    )

    refused = await other.request("GET", callback, follow_redirects=False)

    assert refused.status_code == 302
    fragment = parse_qs(urlsplit(refused.headers["location"]).fragment)
    assert fragment["error"] == ["oauth_failed"]
    assert github.requests == []
    assert await _rows(test_db_session, User, User.email == github.email) == []

    _code(await own.request("GET", callback, follow_redirects=False))


@pytest.mark.anyio
async def test_github_sign_in_leaves_another_github_provider_and_its_links_alone(
    browser, github, test_db_session, viewer_id, same_origin_urls
):
    """Both providers know the same GitHub id, linked to different accounts."""
    existing = await _github_provider(test_db_session, GitHubStandIn())
    test_db_session.add(
        OAuthAccount(
            provider_id=existing.id, user_id=viewer_id, subject=str(github.user_id)
        )
    )
    await test_db_session.commit()
    provider = await _github_provider(test_db_session, github)

    async def stored():
        db = test_db_session
        return (
            await _rows(db, OAuthProvider, OAuthProvider.id == existing.id),
            await _rows(db, OAuthAccount, OAuthAccount.provider_id == existing.id),
            await _rows(db, OAuthAccount, OAuthAccount.user_id == viewer_id),
        )

    before = await stored()

    user_id = await _github_sign_in(browser, github, provider.slug)

    assert user_id != viewer_id
    assert await stored() == before
    assert [len(rows) for rows in before] == [1, 1, 1]


class OidcStandIn:
    """An OpenID provider whose discovery document names *issuer*.

    It signs the ID token each code buys with the key its document points at.
    """

    KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    BASE = "https://idp.example"

    def __init__(self, discovery_url: str, issuer: str):
        self.discovery_url = discovery_url
        self.issuer = issuer
        self.client_id = str(uuid.uuid4())
        self._id_tokens: dict[str, str] = {}

    def authorize(self, url: str, claims: dict) -> str:
        """Sign someone in with *claims*; return the callback's query string."""
        assert url.startswith(f"{self.BASE}/authorize?"), url
        query = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        now = datetime.now(UTC)
        code = secrets.token_urlsafe(16)
        self._id_tokens[code] = jwt.encode(
            {
                "aud": self.client_id,
                "iat": now,
                "exp": now + timedelta(minutes=5),
                "nonce": query["nonce"],
                "email_verified": True,
                **claims,
            },
            self.KEY,
            algorithm="RS256",
            headers={"kid": "k1"},
        )
        return urlencode({"code": code, "state": query["state"]})

    def respond(self, request) -> tuple[int, object]:
        route = (request.method, str(request.url))
        if route == ("GET", self.discovery_url):
            return 200, {
                "issuer": self.issuer,
                "authorization_endpoint": f"{self.BASE}/authorize",
                "token_endpoint": f"{self.BASE}/token",
                "jwks_uri": f"{self.BASE}/keys",
                "id_token_signing_alg_values_supported": ["RS256"],
            }
        if route == ("GET", f"{self.BASE}/keys"):
            key = RSAAlgorithm.to_jwk(self.KEY.public_key(), as_dict=True)
            return 200, {"keys": [{**key, "kid": "k1", "use": "sig", "alg": "RS256"}]}
        if route == ("POST", f"{self.BASE}/token"):
            code = parse_qs(request.content.decode())["code"][0]
            return 200, {
                "access_token": secrets.token_urlsafe(32),
                "token_type": "Bearer",
                "id_token": self._id_tokens.pop(code),
            }
        return 404, {}


MICROSOFT = "https://login.microsoftonline.com"
TENANT = "aaaabbbb-0000-cccc-1111-dddd2222eeee"
OTHER_TENANT = "bbbbcccc-1111-dddd-2222-eeee3333ffff"
# The tenant Microsoft signs personal accounts in from.
PERSONAL_ACCOUNTS = "9188040d-6c67-4c5b-b112-36a304b66dad"
B2C = "https://contoso.b2clogin.com"

# Provider type, issuer base of the discovery URL, issuer in the document, and
# issuer in the ID token. Only the last two rows have an issuer that matches
# the discovery URL.
OIDC_PROVIDERS = {
    "microsoft common": (
        "microsoft",
        f"{MICROSOFT}/common/v2.0",
        f"{MICROSOFT}/{{tenantid}}/v2.0",
        f"{MICROSOFT}/{TENANT}/v2.0",
    ),
    "microsoft organizations": (
        "microsoft",
        f"{MICROSOFT}/organizations/v2.0",
        f"{MICROSOFT}/{{tenantid}}/v2.0",
        f"{MICROSOFT}/{TENANT}/v2.0",
    ),
    "microsoft consumers": (
        "microsoft",
        f"{MICROSOFT}/consumers/v2.0",
        f"{MICROSOFT}/{PERSONAL_ACCOUNTS}/v2.0",
        f"{MICROSOFT}/{PERSONAL_ACCOUNTS}/v2.0",
    ),
    "microsoft tenant domain": (
        "microsoft",
        f"{MICROSOFT}/contoso.onmicrosoft.com/v2.0",
        f"{MICROSOFT}/{TENANT}/v2.0",
        f"{MICROSOFT}/{TENANT}/v2.0",
    ),
    "azure b2c": (
        "oidc",
        f"{B2C}/contoso.onmicrosoft.com/b2c_1_signupsignin1/v2.0",
        f"{B2C}/{TENANT}/v2.0/",
        f"{B2C}/{TENANT}/v2.0/",
    ),
    "microsoft tenant id": (
        "microsoft",
        f"{MICROSOFT}/{TENANT}/v2.0",
        f"{MICROSOFT}/{TENANT}/v2.0",
        f"{MICROSOFT}/{TENANT}/v2.0",
    ),
    "generic": (
        "oidc",
        "https://idp.example/realms/gis",
        "https://idp.example/realms/gis",
        "https://idp.example/realms/gis",
    ),
}


@pytest.fixture
def oidc_sign_in(browser, monkeypatch, test_db_session, same_origin_urls):
    """Return ``start(name)``, giving a callable that signs in with the given claims.

    It runs login and callback over HTTP with only the provider's own answers
    faked, and returns the callback's response with the nonce it started with.
    """

    async def start(name: str):
        provider_type, base, document_issuer, token_issuer = OIDC_PROVIDERS[name]
        idp = OidcStandIn(f"{base}/.well-known/openid-configuration", document_issuer)
        _answer_outbound_requests(monkeypatch, idp.respond)
        provider = await create_provider(
            test_db_session,
            OAuthProviderCreate(
                slug=f"oidc-{uuid.uuid4().hex[:8]}",
                display_name=name,
                provider_type=provider_type,
                client_id=idp.client_id,
                client_secret=secrets.token_urlsafe(32),
                discovery_url=idp.discovery_url,
            ),
        )
        await test_db_session.commit()
        path = f"/auth/oauth/{provider.slug}"

        async def sign_in(**claims):
            identity = {
                "iss": token_issuer,
                "tid": token_issuer.split("/")[3],
                "sub": secrets.token_hex(8),
                "email": f"{secrets.token_hex(6)}@example.com",
            } | claims
            nonce = secrets.token_urlsafe(32)
            started = await browser.request(
                "GET", f"{path}/login?nonce={nonce}", follow_redirects=False
            )
            assert started.status_code == 302, started.text
            query = idp.authorize(started.headers["location"], identity)
            response = await browser.request(
                "GET", f"{path}/callback?{query}", follow_redirects=False
            )
            return response, nonce

        return sign_in

    return start


async def _signed_in_user(browser, sign_in, **claims) -> uuid.UUID:
    response, nonce = await sign_in(**claims)
    session = await browser.exchange(_code(response), nonce=nonce)
    assert session.status_code == 200, session.text
    return _subject(session.json()["access_token"])


@pytest.mark.anyio
@pytest.mark.parametrize("name", OIDC_PROVIDERS)
async def test_oidc_sign_in_works_whatever_form_the_issuer_takes(
    browser, oidc_sign_in, name
):
    sign_in = await oidc_sign_in(name)

    user_id = await _signed_in_user(browser, sign_in, sub="same-person")

    assert await _signed_in_user(browser, sign_in, sub="same-person") == user_id


@pytest.mark.anyio
@pytest.mark.parametrize("name", OIDC_PROVIDERS)
@pytest.mark.parametrize("flaw", ["wrong audience", "expired", "unrelated issuer"])
async def test_oidc_sign_in_refuses_a_token_not_meant_for_it(
    oidc_sign_in, test_db_session, name, flaw
):
    claims = {
        "wrong audience": {"aud": "another-client"},
        "expired": {"exp": datetime.now(UTC) - timedelta(hours=1)},
        "unrelated issuer": {"iss": "https://elsewhere.example"},
    }[flaw]
    sign_in = await oidc_sign_in(name)

    await _assert_refused(test_db_session, sign_in, **claims)


@pytest.mark.anyio
@pytest.mark.parametrize("name", ["microsoft tenant domain", "microsoft tenant id"])
async def test_a_provider_for_one_tenant_refuses_another_tenants_token(
    oidc_sign_in, test_db_session, name
):
    sign_in = await oidc_sign_in(name)

    await _assert_refused(
        test_db_session,
        sign_in,
        iss=f"{MICROSOFT}/{OTHER_TENANT}/v2.0",
        tid=OTHER_TENANT,
    )


@pytest.mark.anyio
@pytest.mark.parametrize("name", ["microsoft common", "microsoft organizations"])
async def test_a_multitenant_provider_accepts_any_tenant_and_keeps_them_apart(
    browser, oidc_sign_in, test_db_session, name
):
    """The same ``sub`` in two tenants is two people; ``iss`` must agree with ``tid``."""
    sign_in = await oidc_sign_in(name)
    other = {"iss": f"{MICROSOFT}/{OTHER_TENANT}/v2.0", "sub": "shared"}

    first = await _signed_in_user(browser, sign_in, sub="shared")
    second = await _signed_in_user(browser, sign_in, **other, tid=OTHER_TENANT)

    assert first != second
    await _assert_refused(test_db_session, sign_in, **other, tid=TENANT)


async def _assert_refused(db, sign_in, **claims) -> None:
    email = f"refused-{secrets.token_hex(6)}@example.com"

    response, _ = await sign_in(**claims, email=email)

    assert response.status_code == 302, response.text
    fragment = parse_qs(urlsplit(response.headers["location"]).fragment)
    assert fragment["error"] == ["oauth_failed"]
    assert await _rows(db, User, User.email == email) == []
