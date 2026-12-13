"""Tests for OAuth/OIDC integration."""

import uuid
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import select, update
from starlette.requests import Request
from starlette.responses import RedirectResponse


_SAML_ONLY_SERVICE_INPUTS = (
    ("provider_type", "saml"),
    ("idp_entity_id", "https://idp.example.test/entity"),
    ("idp_sso_url", "https://idp.example.test/sso"),
    (
        "idp_certificate",
        "-----BEGIN CERTIFICATE-----\ntest\n-----END CERTIFICATE-----",
    ),
    ("sp_entity_id", "https://sp.example.test/saml/metadata"),
)

_PAID_IDP_MAPPING_SERVICE_INPUTS = (
    ("group_claim", "groups"),
    ("group_role_mapping", {"admins": "admin"}),
)


# ---------------------------------------------------------------------------
# Edition-state isolation
# Mirrors backend/tests/test_edition.py:11-22. Local autouse fixture so
# edition mutations in tests do not leak across the module.
# ---------------------------------------------------------------------------


def _reset_edition():
    """Reset edition singleton to pristine community state."""
    import app.core.edition as ed_mod

    ed_mod._info = None


@pytest.fixture(autouse=True)
def _clean_edition():
    _reset_edition()
    yield
    _reset_edition()


# ---------------------------------------------------------------------------
# client_session fixture override
#
# test_db_session opens a SEPARATE asyncpg connection from client's
# override_get_db (each NullPool session_factory() call yields a fresh
# connection). Under -n 4 / -n auto, the client's connection may have an
# in-progress READ COMMITTED snapshot taken BEFORE test_db_session.commit(),
# so the new OAuth provider is invisible to the subsequent client.get(...)
# → 404 instead of the expected 302.
#
# client_session resolves the SAME override_get_db factory client uses, so
# commit() is immediately visible to the subsequent client.get(...). This is
# the smallest-blast-radius fix (test-isolation layer only; no
# production-code change and no broader fixture refactor).
# ---------------------------------------------------------------------------


@pytest.fixture
async def client_session(client):
    """Yield an async session that shares client's override_get_db factory.

    Forces single-factory writes-then-reads so commit() is immediately
    visible to subsequent client.get() calls under -n 4 / -n auto. Replaces
    test_db_session where direct DB writes
    and HTTP requests in the same test body race the connection-pool
    snapshot under parallel mode.

    Smallest blast radius: only this
    file changes; sibling tests in test_oauth.py keep test_db_session.

    Implementation note: httpx AsyncClient does not expose .app directly;
    we import the FastAPI app from app.api.main (same import path used by
    the `client` fixture in conftest.py:1312). The `client` parameter is
    declared to enforce fixture ordering so dependency_overrides[get_db]
    is installed before this fixture resolves the override.
    """
    from app.core.dependencies import get_db
    from app.api.main import app

    overridden_get_db = app.dependency_overrides[get_db]
    async for session in overridden_get_db():
        yield session


# ---------------------------------------------------------------------------
# Ensure public_app_url is configured
#
# The OAuth login + callback handlers call get_public_app_url(..., for_external_use=True)
# which raises PublicUrlNotConfiguredError when settings.public_app_url is None
# (the v13.12 hardening — refuses to fall back to request-origin
# for external-use URLs to prevent X-Forwarded-Host hijacking).
#
# In full sequential pytest, these 3 OAuth tests "accidentally" passed because
# an earlier test (somewhere in test_dataset_metadata_idor.py family) primed
# the _PUBLIC_URL_CACHE module-global. Under -n 4 / -n auto, the worker that
# runs the OAuth tests may NOT be the same worker that ran the priming test,
# so the cache is empty and OAuth callback returns 500.
#
# `_ensure_public_app_url` fixture pins settings.public_app_url for the duration
# of the 3 OAuth callback/login tests, making them self-contained regardless
# of test-order or worker scheduling. The connection-snapshot gap alone did not
# explain the failures; the order-dependent public_app_url priming did.
# ---------------------------------------------------------------------------


@pytest.fixture
def _ensure_public_app_url(monkeypatch):
    """Set settings.public_app_url so OAuth login/callback handlers don't 500.

    OAuth's get_public_app_url(for_external_use=True) requires explicit
    PUBLIC_APP_URL configuration. This fixture
    pins it to a test URL for the 3 OAuth callback/login tests so they are
    deterministic across sequential, -n 4, and -n auto modes.
    """
    import app.core.public_urls as public_urls
    from app.core.config import settings

    monkeypatch.setattr(settings, "public_app_url", "http://test", raising=False)
    monkeypatch.setattr(settings, "public_api_url", "http://test/api", raising=False)

    # Reset the module-global URL cache so the next call re-reads from settings
    # (the cache may have been populated by an earlier test in this process
    # with whatever happened to be in settings at that moment).
    # Stored rows shadow settings, so ignore whatever an earlier test left.
    async def _no_persisted_overrides(_db):
        return {}

    monkeypatch.setattr(
        public_urls, "_load_public_url_overrides", _no_persisted_overrides
    )
    saved = public_urls._PUBLIC_URL_CACHE
    public_urls._PUBLIC_URL_CACHE = None
    yield
    public_urls._PUBLIC_URL_CACHE = saved


# ---------------------------------------------------------------------------
# Encryption roundtrip
# ---------------------------------------------------------------------------


class TestSecretEncryption:
    def test_encrypt_returns_different_string(self):
        from app.modules.auth.oauth.encryption import encrypt_secret

        result = encrypt_secret("my-secret")
        assert result != "my-secret"
        assert len(result) > 0

    def test_decrypt_roundtrip(self):
        from app.modules.auth.oauth.encryption import decrypt_secret, encrypt_secret

        original = "my-secret"
        encrypted = encrypt_secret(original)
        assert decrypt_secret(encrypted) == original

    def test_legacy_key_is_the_hkdf_derivation_of_the_jwt_secret(self, monkeypatch):
        """Ciphertexts stored before SECRET_ENCRYPTION_KEY existed open only
        under this exact derivation, so its output is pinned to a known value."""
        from cryptography.fernet import Fernet
        from pydantic import SecretStr

        from app.core.config import settings
        from app.modules.auth.oauth.encryption import _jwt_derived_fernet

        monkeypatch.setattr(
            settings,
            "jwt_secret_key",
            SecretStr("legacy-jwt-secret-for-the-hkdf-test"),
        )
        # HKDF-SHA256 of the secret above, salt b"geolens-oauth-secrets",
        # info b"fernet-key", url-safe base64.
        expected = Fernet("TR_YkWNBRemdERpVFqucZTEUIigEAZBYlfLGORV6-8g=")

        assert expected.decrypt(_jwt_derived_fernet().encrypt(b"v")) == b"v"
        assert _jwt_derived_fernet().decrypt(expected.encrypt(b"v")) == b"v"


# ---------------------------------------------------------------------------
# Models: OAuthProvider columns
# ---------------------------------------------------------------------------


class TestOAuthProviderModel:
    def test_has_required_columns(self):
        from app.modules.auth.oauth.models import OAuthProvider

        mapper = OAuthProvider.__table__
        col_names = {c.name for c in mapper.columns}
        expected = {
            "id",
            "slug",
            "display_name",
            "provider_type",
            "client_id",
            "client_secret_encrypted",
            "discovery_url",
            "authorize_url",
            "token_url",
            "userinfo_url",
            "scopes",
            "default_role",
            "group_claim",
            "group_role_mapping",
            "enabled",
            "created_at",
            "updated_at",
        }
        assert expected.issubset(col_names), f"Missing: {expected - col_names}"


class TestOAuthAccountModel:
    def test_has_tenant_scoped_unique_indexes(self):
        from app.modules.auth.oauth.models import OAuthAccount

        table = OAuthAccount.__table__
        indexes = {index.name: index for index in table.indexes}
        assert "uq_oauth_accounts_provider_subject_global" in indexes
        assert "uq_oauth_accounts_provider_subject_tenant" in indexes
        assert indexes["uq_oauth_accounts_provider_subject_global"].unique is True
        assert indexes["uq_oauth_accounts_provider_subject_tenant"].unique is True
        assert [
            column.name
            for column in indexes["uq_oauth_accounts_provider_subject_tenant"].columns
        ] == ["tenant_id", "provider_id", "subject"]

    def test_has_provider_and_user_fks(self):
        from app.modules.auth.oauth.models import OAuthAccount

        col_names = {c.name for c in OAuthAccount.__table__.columns}
        assert "provider_id" in col_names
        assert "user_id" in col_names
        assert "tenant_id" in col_names
        assert "subject" in col_names
        assert OAuthAccount.__table__.c.tenant_id.nullable is True


class TestUserAuthProviderColumn:
    def test_user_has_auth_provider(self):
        from app.modules.auth.models import User

        col_names = {c.name for c in User.__table__.columns}
        assert "auth_provider" in col_names

    def test_auth_provider_defaults_to_local(self):
        from app.modules.auth.models import User

        col = User.__table__.c.auth_provider
        assert col.server_default is not None
        assert "local" in str(col.server_default.arg)


# ---------------------------------------------------------------------------
# CRUD service tests
# ---------------------------------------------------------------------------


class TestOAuthProviderCRUD:
    """Test provider CRUD operations via service layer."""

    @pytest.mark.parametrize(
        ("field", "value"),
        _SAML_ONLY_SERVICE_INPUTS,
        ids=[field for field, _value in _SAML_ONLY_SERVICE_INPUTS],
    )
    async def test_create_provider_community_rejects_direct_saml_input(
        self, field, value
    ):
        """The service gate survives callers that bypass Pydantic validation."""
        from app.modules.auth.oauth.schemas import (
            SAML_PROVIDER_ERROR,
            SAML_PROVIDER_FIELDS,
            OAuthProviderCreate,
        )
        from app.modules.auth.oauth.service import create_provider

        covered_fields = {
            name
            for name, _value in _SAML_ONLY_SERVICE_INPUTS
            if name != "provider_type"
        }
        assert covered_fields == set(SAML_PROVIDER_FIELDS)
        payload = {
            "slug": "direct-community-create",
            "display_name": "Direct Community Create",
            "provider_type": "oidc",
            "client_id": "direct-client",
            "client_secret": "direct-secret",
            field: value,
        }
        data = OAuthProviderCreate.model_construct(**payload)
        db = MagicMock()

        with pytest.raises(ValueError, match=SAML_PROVIDER_ERROR):
            await create_provider(db, data)

        db.add.assert_not_called()

    @pytest.mark.parametrize(
        ("field", "value"),
        _SAML_ONLY_SERVICE_INPUTS,
        ids=[field for field, _value in _SAML_ONLY_SERVICE_INPUTS],
    )
    async def test_update_provider_community_rejects_direct_saml_input(
        self, field, value
    ):
        """Every SAML-only update is rejected after bypassing schema validators."""
        from app.modules.auth.oauth.models import OAuthProvider
        from app.modules.auth.oauth.schemas import (
            SAML_PROVIDER_ERROR,
            OAuthProviderUpdate,
        )
        from app.modules.auth.oauth.service import update_provider

        provider = OAuthProvider(
            id=uuid.uuid4(),
            slug="direct-community-update",
            display_name="Direct Community Update",
            provider_type="oidc",
            client_id="direct-client",
            client_secret_encrypted="encrypted-secret",
        )
        data = OAuthProviderUpdate.model_construct(**{field: value})
        locked_result = MagicMock()
        locked_result.scalar_one.return_value = provider
        db = MagicMock()
        db.execute = AsyncMock(return_value=locked_result)

        with pytest.raises(ValueError, match=SAML_PROVIDER_ERROR):
            await update_provider(db, provider, data)

        db.execute.assert_awaited_once()

    @pytest.mark.parametrize(
        ("field", "value"),
        _PAID_IDP_MAPPING_SERVICE_INPUTS,
        ids=[field for field, _value in _PAID_IDP_MAPPING_SERVICE_INPUTS],
    )
    async def test_create_provider_community_rejects_direct_paid_mapping_input(
        self, field, value
    ):
        """The service rejects paid IdP mapping when schema validation is bypassed."""
        from app.modules.auth.oauth.schemas import (
            IDP_MAPPING_ERROR,
            OAuthProviderCreate,
        )
        from app.modules.auth.oauth.service import create_provider

        data = OAuthProviderCreate.model_construct(
            slug="direct-community-mapping-create",
            display_name="Direct Community Mapping Create",
            provider_type="oidc",
            client_id="direct-client",
            client_secret="direct-secret",
            **{field: value},
        )
        db = MagicMock()

        with pytest.raises(ValueError, match=IDP_MAPPING_ERROR):
            await create_provider(db, data)

        db.add.assert_not_called()

    @pytest.mark.parametrize(
        ("field", "value"),
        _PAID_IDP_MAPPING_SERVICE_INPUTS,
        ids=[field for field, _value in _PAID_IDP_MAPPING_SERVICE_INPUTS],
    )
    async def test_update_provider_community_rejects_direct_paid_mapping_input(
        self, field, value
    ):
        """The update service independently enforces the paid mapping boundary."""
        from app.modules.auth.oauth.models import OAuthProvider
        from app.modules.auth.oauth.schemas import (
            IDP_MAPPING_ERROR,
            OAuthProviderUpdate,
        )
        from app.modules.auth.oauth.service import update_provider

        provider = OAuthProvider(
            id=uuid.uuid4(),
            slug="direct-community-mapping-update",
            display_name="Direct Community Mapping Update",
            provider_type="oidc",
            client_id="direct-client",
            client_secret_encrypted="encrypted-secret",
        )
        data = OAuthProviderUpdate.model_construct(**{field: value})
        locked_result = MagicMock()
        locked_result.scalar_one.return_value = provider
        db = MagicMock()
        db.execute = AsyncMock(return_value=locked_result)

        with pytest.raises(ValueError, match=IDP_MAPPING_ERROR):
            await update_provider(db, provider, data)

        db.execute.assert_awaited_once()

    async def test_create_provider_community_allows_direct_mapping_clear_values(
        self, monkeypatch
    ):
        """The service preserves the None/empty-map Community clear carve-out."""
        from app.modules.auth.oauth.schemas import OAuthProviderCreate
        from app.modules.auth.oauth.service import create_provider

        monkeypatch.setattr(
            "app.modules.auth.oauth.service.encrypt_secret", lambda value: value
        )
        data = OAuthProviderCreate.model_construct(
            slug="direct-community-mapping-clear",
            display_name="Direct Community Mapping Clear",
            provider_type="oidc",
            discovery_url="https://idp.example.com/.well-known/openid-configuration",
            client_id="direct-client",
            client_secret="direct-secret",
            group_claim=None,
            group_role_mapping={},
        )
        db = MagicMock()
        db.flush = AsyncMock()
        db.refresh = AsyncMock()

        provider = await create_provider(db, data)

        assert provider.group_claim is None
        assert provider.group_role_mapping == {}
        db.add.assert_called_once_with(provider)

    async def test_update_provider_community_allows_direct_mapping_clear_values(self):
        """The update service allows clearing legacy paid mapping state."""
        from app.modules.auth.oauth.models import OAuthProvider
        from app.modules.auth.oauth.schemas import OAuthProviderUpdate
        from app.modules.auth.oauth.service import update_provider

        provider = OAuthProvider(
            id=uuid.uuid4(),
            slug="direct-community-mapping-clear",
            display_name="Direct Community Mapping Clear",
            provider_type="oidc",
            client_id="direct-client",
            client_secret_encrypted="encrypted-secret",
            group_claim="groups",
            group_role_mapping={"admins": "admin"},
        )
        data = OAuthProviderUpdate.model_construct(
            group_claim=None,
            group_role_mapping={},
        )
        locked_result = MagicMock()
        locked_result.scalar_one.return_value = provider
        db = MagicMock()
        db.execute = AsyncMock(return_value=locked_result)
        db.flush = AsyncMock()
        db.refresh = AsyncMock()

        updated = await update_provider(db, provider, data)

        assert updated.group_claim is None
        assert updated.group_role_mapping == {}

    async def test_create_provider_encrypts_secret(self, client, test_db_session):
        from app.modules.auth.oauth.schemas import OAuthProviderCreate
        from app.modules.auth.oauth.service import create_provider

        data = OAuthProviderCreate(
            slug="test-google",
            display_name="Google",
            provider_type="google",
            client_id="google-client-id",
            client_secret="super-secret-123",
            discovery_url="https://accounts.google.com/.well-known/openid-configuration",
        )
        provider = await create_provider(test_db_session, data)

        assert provider.slug == "test-google"
        assert provider.client_id == "google-client-id"
        # Secret must be encrypted, not stored in plaintext
        assert provider.client_secret_encrypted != "super-secret-123"
        assert len(provider.client_secret_encrypted) > 0

    async def test_get_provider_by_slug(self, client, test_db_session):
        from app.modules.auth.oauth.schemas import OAuthProviderCreate
        from app.modules.auth.oauth.service import create_provider, get_provider_by_slug

        data = OAuthProviderCreate(
            slug=f"slug-test-{uuid.uuid4().hex[:6]}",
            display_name="Test Provider",
            provider_type="oidc",
            discovery_url="https://idp.example.com/.well-known/openid-configuration",
            client_id="test-client",
            client_secret="test-secret",
        )
        created = await create_provider(test_db_session, data)

        found = await get_provider_by_slug(test_db_session, data.slug)
        assert found is not None
        assert found.id == created.id
        assert found.slug == data.slug

    async def test_get_provider_by_slug_not_found(self, client, test_db_session):
        from app.modules.auth.oauth.service import get_provider_by_slug

        result = await get_provider_by_slug(test_db_session, "nonexistent")
        assert result is None

    async def test_update_provider_re_encrypts_secret(self, client, test_db_session):
        from app.modules.auth.oauth.encryption import decrypt_secret
        from app.modules.auth.oauth.schemas import (
            OAuthProviderCreate,
            OAuthProviderUpdate,
        )
        from app.modules.auth.oauth.service import create_provider, update_provider

        data = OAuthProviderCreate(
            slug=f"update-test-{uuid.uuid4().hex[:6]}",
            display_name="Update Test",
            provider_type="oidc",
            discovery_url="https://idp.example.com/.well-known/openid-configuration",
            client_id="old-client",
            client_secret="old-secret",
        )
        provider = await create_provider(test_db_session, data)
        old_encrypted = provider.client_secret_encrypted

        update_data = OAuthProviderUpdate(
            client_secret="new-secret",
            display_name="Updated Name",
        )
        updated = await update_provider(test_db_session, provider, update_data)

        assert updated.display_name == "Updated Name"
        assert updated.client_secret_encrypted != old_encrypted
        assert decrypt_secret(updated.client_secret_encrypted) == "new-secret"

    async def test_delete_provider(self, client, test_db_session):
        from app.modules.auth.oauth.schemas import OAuthProviderCreate
        from app.modules.auth.oauth.service import (
            create_provider,
            delete_provider,
            get_provider_by_slug,
        )

        data = OAuthProviderCreate(
            slug=f"delete-test-{uuid.uuid4().hex[:6]}",
            display_name="Delete Test",
            provider_type="oidc",
            discovery_url="https://idp.example.com/.well-known/openid-configuration",
            client_id="del-client",
            client_secret="del-secret",
        )
        provider = await create_provider(test_db_session, data)
        slug = provider.slug

        await delete_provider(test_db_session, provider)
        result = await get_provider_by_slug(test_db_session, slug)
        assert result is None

    async def test_list_enabled_providers(self, client, test_db_session):
        from app.modules.auth.oauth.schemas import OAuthProviderCreate
        from app.modules.auth.oauth.service import create_provider, list_providers

        suffix = uuid.uuid4().hex[:6]
        # Create enabled provider
        enabled_data = OAuthProviderCreate(
            slug=f"enabled-{suffix}",
            display_name="Enabled",
            provider_type="google",
            client_id="en-client",
            client_secret="en-secret",
            enabled=True,
        )
        await create_provider(test_db_session, enabled_data)

        # Create disabled provider
        disabled_data = OAuthProviderCreate(
            slug=f"disabled-{suffix}",
            display_name="Disabled",
            provider_type="microsoft",
            client_id="dis-client",
            client_secret="dis-secret",
            enabled=False,
        )
        await create_provider(test_db_session, disabled_data)

        enabled_list = await list_providers(test_db_session, enabled_only=True)
        enabled_slugs = {p.slug for p in enabled_list}
        assert f"enabled-{suffix}" in enabled_slugs
        assert f"disabled-{suffix}" not in enabled_slugs

    async def test_crud_lifecycle(self, client, test_db_session):
        """Full CRUD lifecycle: create -> read -> update -> delete."""
        from app.modules.auth.oauth.encryption import decrypt_secret
        from app.modules.auth.oauth.schemas import (
            OAuthProviderCreate,
            OAuthProviderUpdate,
        )
        from app.modules.auth.oauth.service import (
            create_provider,
            delete_provider,
            get_provider_by_slug,
            update_provider,
        )

        slug = f"lifecycle-{uuid.uuid4().hex[:6]}"

        # Create
        provider = await create_provider(
            test_db_session,
            OAuthProviderCreate(
                slug=slug,
                display_name="Lifecycle",
                provider_type="oidc",
                discovery_url="https://idp.example.com/.well-known/openid-configuration",
                client_id="lc-client",
                client_secret="lc-secret",
            ),
        )
        assert provider.id is not None
        assert decrypt_secret(provider.client_secret_encrypted) == "lc-secret"

        # Read
        found = await get_provider_by_slug(test_db_session, slug)
        assert found is not None
        assert found.id == provider.id

        # Update
        updated = await update_provider(
            test_db_session,
            found,
            OAuthProviderUpdate(display_name="Updated Lifecycle"),
        )
        assert updated.display_name == "Updated Lifecycle"

        # Delete
        await delete_provider(test_db_session, updated)
        assert await get_provider_by_slug(test_db_session, slug) is None

    async def test_encryption_roundtrip_in_crud(self, client, test_db_session):
        """Verify encrypt/decrypt works through the full CRUD path."""
        from app.modules.auth.oauth.encryption import decrypt_secret
        from app.modules.auth.oauth.schemas import OAuthProviderCreate
        from app.modules.auth.oauth.service import create_provider

        secret = "my-super-secret-client-key-12345"
        provider = await create_provider(
            test_db_session,
            OAuthProviderCreate(
                slug=f"enc-roundtrip-{uuid.uuid4().hex[:6]}",
                display_name="Enc Test",
                provider_type="google",
                client_id="enc-client",
                client_secret=secret,
            ),
        )

        # Encrypted value in DB is not plaintext
        assert provider.client_secret_encrypted != secret
        # Decrypted value matches original
        assert decrypt_secret(provider.client_secret_encrypted) == secret


# ---------------------------------------------------------------------------
# Schema tests
# ---------------------------------------------------------------------------


class TestOAuthSchemas:
    def test_response_excludes_client_secret(self):
        from app.modules.auth.oauth.schemas import OAuthProviderResponse

        field_names = set(OAuthProviderResponse.model_fields.keys())
        assert "client_secret" not in field_names
        assert "client_secret_encrypted" not in field_names
        assert "client_id" in field_names

    def test_public_schema_minimal(self):
        from app.modules.auth.oauth.schemas import OAuthProviderPublic

        field_names = set(OAuthProviderPublic.model_fields.keys())
        assert field_names == {"slug", "display_name", "provider_type"}


# ---------------------------------------------------------------------------
# OAuth flow tests
# ---------------------------------------------------------------------------


class TestFindOrCreateOAuthUser:
    """Test user find-or-create logic for OAuth login."""

    @pytest.fixture(autouse=True)
    def _registration_on(self, monkeypatch):
        """JIT provisioning now honours REGISTRATION_ENABLED, whose
        shipped default is False. These cases are about the provisioning logic
        itself, so they run with the operator switch on; the gate has its own
        tests in tests/test_oauth_registration_gate_1778.py."""
        from unittest.mock import AsyncMock

        from app.modules.auth.oauth import service as oauth_service

        monkeypatch.setattr(
            oauth_service.REGISTRATION_ENABLED,
            "get_uncached",
            AsyncMock(return_value=True),
        )

    async def _create_test_provider(self, db, **overrides):
        """Helper: create an OAuthProvider in the test DB."""
        from app.modules.auth.oauth.schemas import OAuthProviderCreate
        from app.modules.auth.oauth.service import create_provider

        suffix = uuid.uuid4().hex[:6]
        defaults = dict(
            slug=f"test-provider-{suffix}",
            display_name="Test Provider",
            provider_type="oidc",
            discovery_url="https://idp.example.com/.well-known/openid-configuration",
            client_id=f"client-{suffix}",
            client_secret="test-secret",
            enabled=True,
            default_role="viewer",
        )
        defaults.update(overrides)
        return await create_provider(db, OAuthProviderCreate(**defaults))

    async def test_auto_create_user(self, client, test_db_session):
        """New verified email auto-creates user with default role
        and auth_provider='oauth'. email_verified=True is
        required for the email to be claimed on the new user."""
        from app.modules.auth.oauth.service import find_or_create_oauth_user

        provider = await self._create_test_provider(test_db_session)
        await test_db_session.commit()

        userinfo = {
            "sub": "new-user-sub-123",
            "email": f"newuser-{uuid.uuid4().hex[:6]}@example.com",
            "email_verified": True,  # Required for email to persist
            "name": "New User",
        }
        user = await find_or_create_oauth_user(test_db_session, provider, userinfo, {})
        await test_db_session.commit()

        assert user is not None
        assert user.email == userinfo["email"]
        assert user.auth_provider == "oauth"
        assert user.password_hash is None
        assert user.is_active is True
        assert user.status == "active"

        # Should have the provider's default_role
        role_names = {r.name for r in user.roles}
        assert "viewer" in role_names

    async def test_jit_persists_email_verified_claim(self, client, test_db_session):
        """JIT provisioning persists the IdP's email_verified claim.

        The User(...) construction omitted the field, so every SSO account
        persisted the model default (false) — 27 of 27 on the public demo. Both
        halves of the persisted expression are covered: a verified claim stores
        True, and an unverified one leaves False (its email is dropped,
        so there is nothing verified to record).
        """
        from app.modules.auth.oauth.service import find_or_create_oauth_user

        provider = await self._create_test_provider(test_db_session)
        await test_db_session.commit()

        verified = await find_or_create_oauth_user(
            test_db_session,
            provider,
            {
                "sub": f"verified-{uuid.uuid4().hex[:6]}",
                "email": f"verified-{uuid.uuid4().hex[:6]}@example.com",
                "email_verified": True,
                "name": "Verified User",
            },
            {},
        )
        await test_db_session.commit()
        assert verified.email is not None
        assert verified.email_verified is True

        # No email_verified claim: drops the email, so nothing is verified.
        unverified = await find_or_create_oauth_user(
            test_db_session,
            provider,
            {
                "sub": f"unverified-{uuid.uuid4().hex[:6]}",
                "email": f"unverified-{uuid.uuid4().hex[:6]}@example.com",
                "name": "Unverified User",
            },
            {},
        )
        await test_db_session.commit()
        assert unverified.email is None
        assert unverified.email_verified is False

    async def test_returning_user_email_verified_refreshes(
        self, client, test_db_session
    ):
        """A returning OAuth user converges to the IdP's assertion.

        Accounts provisioned before the JIT fix stay false forever otherwise;
        the migration only backfills provably-verified GitHub rows, so this is
        how OIDC populations catch up.
        """
        from app.modules.auth.models import User
        from app.modules.auth.oauth.models import OAuthAccount
        from app.modules.auth.oauth.service import find_or_create_oauth_user

        provider = await self._create_test_provider(test_db_session)
        email = f"returning-{uuid.uuid4().hex[:6]}@example.com"
        subject = f"returning-sub-{uuid.uuid4().hex[:6]}"
        legacy_user = User(
            username=f"returning-{uuid.uuid4().hex[:6]}",
            email=email,
            auth_provider="oauth",
            status="active",
            is_active=True,
            email_verified=False,
        )
        test_db_session.add(legacy_user)
        await test_db_session.flush()
        test_db_session.add(
            OAuthAccount(
                provider_id=provider.id, user_id=legacy_user.id, subject=subject
            )
        )
        await test_db_session.commit()

        returned = await find_or_create_oauth_user(
            test_db_session,
            provider,
            {"sub": subject, "email": email, "email_verified": True, "name": "R"},
            {},
        )
        await test_db_session.commit()

        assert returned.id == legacy_user.id
        assert returned.email_verified is True

    async def test_returning_user_email_verified_not_flipped_for_other_email(
        self, client, test_db_session
    ):
        """A verified claim for a DIFFERENT address verifies nothing.

        The IdP asserting it verified some other mailbox says nothing about the
        address this account actually stores.
        """
        from app.modules.auth.models import User
        from app.modules.auth.oauth.models import OAuthAccount
        from app.modules.auth.oauth.service import find_or_create_oauth_user

        provider = await self._create_test_provider(test_db_session)
        subject = f"mismatch-sub-{uuid.uuid4().hex[:6]}"
        legacy_user = User(
            username=f"mismatch-{uuid.uuid4().hex[:6]}",
            email=f"stored-{uuid.uuid4().hex[:6]}@example.com",
            auth_provider="oauth",
            status="active",
            is_active=True,
            email_verified=False,
        )
        test_db_session.add(legacy_user)
        await test_db_session.flush()
        test_db_session.add(
            OAuthAccount(
                provider_id=provider.id, user_id=legacy_user.id, subject=subject
            )
        )
        await test_db_session.commit()

        returned = await find_or_create_oauth_user(
            test_db_session,
            provider,
            {
                "sub": subject,
                "email": f"different-{uuid.uuid4().hex[:6]}@example.com",
                "email_verified": True,
                "name": "M",
            },
            {},
        )
        await test_db_session.commit()

        assert returned.id == legacy_user.id
        assert returned.email_verified is False

    async def test_microsoft_multitenant_no_cross_tenant_bare_sub_match(
        self, client, test_db_session
    ):
        """geolens#303: a legacy bare-``sub`` OAuthAccount must NOT be matched by a
        Microsoft multitenant token from a *different* tenant that shares the bare
        ``sub``. Subjects are tenant-partitioned (``tid:sub``) with no bare-sub
        fallback, so tenant B never resolves to tenant A's local user."""
        from app.modules.auth.models import User
        from app.modules.auth.oauth.models import OAuthAccount
        from app.modules.auth.oauth.service import find_or_create_oauth_user

        provider = await self._create_test_provider(
            test_db_session,
            provider_type="microsoft",
            discovery_url=(
                "https://login.microsoftonline.com/common/v2.0/"
                ".well-known/openid-configuration"
            ),
            default_role="editor",
        )
        tenant_a_user = User(
            username=f"tenanta-{uuid.uuid4().hex[:6]}",
            email=f"tenanta-{uuid.uuid4().hex[:6]}@example.com",
            is_active=True,
            status="active",
            auth_provider="oauth",
        )
        test_db_session.add(tenant_a_user)
        await test_db_session.flush()
        # Legacy bare-sub link belonging to tenant A.
        legacy = OAuthAccount(
            provider_id=provider.id, user_id=tenant_a_user.id, subject="shared-sub"
        )
        test_db_session.add(legacy)
        await test_db_session.commit()

        # Tenant B token: SAME bare sub, different tenant + different verified email.
        userinfo = {
            "sub": "shared-sub",
            "tid": "TENANT-B",
            "iss": "https://login.microsoftonline.com/TENANT-B/v2.0",
            "email": f"tenantb-{uuid.uuid4().hex[:6]}@example.com",
            "email_verified": True,
            "name": "Tenant B User",
        }
        returned = await find_or_create_oauth_user(
            test_db_session, provider, userinfo, {}
        )
        await test_db_session.commit()

        # Tenant B must NOT be resolved to tenant A's user, and the legacy link
        # must be untouched (still bare-sub, still tenant A).
        assert returned.id != tenant_a_user.id
        await test_db_session.refresh(legacy)
        assert legacy.subject == "shared-sub"
        assert legacy.user_id == tenant_a_user.id

    async def test_email_linking(self, client, test_db_session):
        """OAuth login with existing email + verified email links
        to existing user. Also requires email_verified=True."""
        from app.modules.auth.models import User
        from app.modules.auth.oauth.models import OAuthAccount
        from app.modules.auth.oauth.service import find_or_create_oauth_user
        from app.modules.auth.providers.local import hash_password

        email = f"existing-{uuid.uuid4().hex[:6]}@example.com"

        # Create local user first
        local_user = User(
            username=f"localuser-{uuid.uuid4().hex[:6]}",
            email=email,
            password_hash=hash_password("password123"),
            is_active=True,
            status="active",
            auth_provider="local",
            email_verified=True,
        )
        test_db_session.add(local_user)
        await test_db_session.flush()

        provider = await self._create_test_provider(test_db_session)
        await test_db_session.commit()

        userinfo = {
            "sub": "existing-user-sub-456",
            "email": email,
            "email_verified": True,  # Required for auto-link
            "name": "Existing User",
        }
        user = await find_or_create_oauth_user(test_db_session, provider, userinfo, {})
        await test_db_session.commit()

        # Should be the same user, not a new one
        assert user.id == local_user.id
        assert user.email == email

        # Should have created an OAuthAccount link
        result = await test_db_session.execute(
            select(OAuthAccount).where(
                OAuthAccount.provider_id == provider.id,
                OAuthAccount.user_id == local_user.id,
            )
        )
        link = result.scalar_one_or_none()
        assert link is not None
        assert link.subject == "existing-user-sub-456"

    async def test_email_linking_blocked_when_email_unverified_with_collision(
        self, client, test_db_session
    ):
        """An OAuth login with an existing-email collision
        but email_verified=False MUST be refused entirely (raises
        OAuthEmailUnverifiedError) — neither auto-linking the victim's
        account nor creating a new account with the duplicate email."""
        from app.modules.auth.models import User
        from app.modules.auth.oauth.service import (
            OAuthEmailUnverifiedError,
            find_or_create_oauth_user,
        )
        from app.modules.auth.providers.local import hash_password

        email = f"victim-{uuid.uuid4().hex[:6]}@example.com"

        local_user = User(
            username=f"victim-{uuid.uuid4().hex[:6]}",
            email=email,
            password_hash=hash_password("password123"),
            is_active=True,
            status="active",
            auth_provider="local",
        )
        test_db_session.add(local_user)
        await test_db_session.flush()

        provider = await self._create_test_provider(test_db_session)
        await test_db_session.commit()

        # Attacker's IdP-side userinfo with the same email but UNVERIFIED.
        userinfo = {
            "sub": "attacker-sub-999",
            "email": email,
            "email_verified": False,
            "name": "Attacker",
        }

        with pytest.raises(OAuthEmailUnverifiedError) as refusal:
            await find_or_create_oauth_user(test_db_session, provider, userinfo, {})
        assert "Verify your email with your identity provider" in str(refusal.value)
        assert "profile" not in str(refusal.value)

    async def test_unverified_email_collision_persists_no_partial_user(
        self, client, test_db_session
    ):
        """Codex P2 (raise-before-provision invariant): the email_not_verified
        collision branch raises BEFORE any db.add/flush, so the OAuth callback's
        commit-without-rollback path cannot persist a partial User. Pin it — the
        raise must leave the User count unchanged (only the pre-existing victim
        row remains)."""
        from sqlalchemy import func as sa_func
        from sqlalchemy import select as sa_select

        from app.modules.auth.models import User
        from app.modules.auth.oauth.service import (
            OAuthEmailUnverifiedError,
            find_or_create_oauth_user,
        )
        from app.modules.auth.providers.local import hash_password

        email = f"victim-inv-{uuid.uuid4().hex[:6]}@example.com"
        local_user = User(
            username=f"victim-inv-{uuid.uuid4().hex[:6]}",
            email=email,
            password_hash=hash_password("password123"),
            is_active=True,
            status="active",
            auth_provider="local",
        )
        test_db_session.add(local_user)
        await test_db_session.flush()
        provider = await self._create_test_provider(test_db_session)
        await test_db_session.commit()

        before = (
            await test_db_session.execute(sa_select(sa_func.count()).select_from(User))
        ).scalar_one()

        userinfo = {
            "sub": f"attacker-inv-{uuid.uuid4().hex[:8]}",
            "email": email,
            "email_verified": False,
            "name": "Attacker",
        }
        with pytest.raises(OAuthEmailUnverifiedError):
            await find_or_create_oauth_user(test_db_session, provider, userinfo, {})

        after = (
            await test_db_session.execute(sa_select(sa_func.count()).select_from(User))
        ).scalar_one()
        assert after == before, (
            f"Unverified-collision raise must not provision a partial user "
            f"(count {before} -> {after})"
        )

    async def test_email_linking_blocked_when_email_verified_missing(
        self, client, test_db_session
    ):
        """A missing email_verified claim is treated the same
        as email_verified=False — collision case raises."""
        from app.modules.auth.models import User
        from app.modules.auth.oauth.service import (
            OAuthEmailUnverifiedError,
            find_or_create_oauth_user,
        )
        from app.modules.auth.providers.local import hash_password

        email = f"missing-claim-{uuid.uuid4().hex[:6]}@example.com"

        local_user = User(
            username=f"victim2-{uuid.uuid4().hex[:6]}",
            email=email,
            password_hash=hash_password("password123"),
            is_active=True,
            status="active",
            auth_provider="local",
        )
        test_db_session.add(local_user)
        await test_db_session.flush()

        provider = await self._create_test_provider(test_db_session)
        await test_db_session.commit()

        # Note: no `email_verified` key at all
        userinfo = {
            "sub": "missing-claim-sub",
            "email": email,
            "name": "Unknown Verification",
        }
        with pytest.raises(OAuthEmailUnverifiedError):
            await find_or_create_oauth_user(test_db_session, provider, userinfo, {})

    async def _verified_sign_in(self, db, provider, email):
        from app.modules.auth.oauth.service import find_or_create_oauth_user

        userinfo = {
            "sub": f"sso-{uuid.uuid4().hex[:8]}",
            "email": email,
            "email_verified": True,
            "name": "SSO User",
        }
        return await find_or_create_oauth_user(db, provider, userinfo, {})

    async def _link_count(self, db, provider) -> int:
        from sqlalchemy import func as sa_func

        from app.modules.auth.oauth.models import OAuthAccount

        return (
            await db.execute(
                select(sa_func.count())
                .select_from(OAuthAccount)
                .where(OAuthAccount.provider_id == provider.id)
            )
        ).scalar_one()

    async def _self_register(self, db, email) -> uuid.UUID:
        from app.modules.auth.service import AuthService

        user_id = await AuthService(db).register_user(
            username=f"selfreg-{uuid.uuid4().hex[:6]}",
            password="Password-1234",
            email=email,
        )
        await db.commit()
        return user_id

    async def test_email_link_refused_for_self_registered_pending_account(
        self, client, test_db_session
    ):
        """A verified IdP email does not link to a self-registered account
        still awaiting verification or approval."""
        from app.modules.auth.oauth.service import OAuthAccountNotLinkableError

        email = f"pending-{uuid.uuid4().hex[:6]}@example.com"
        await self._self_register(test_db_session, email)
        provider = await self._create_test_provider(test_db_session)
        await test_db_session.commit()

        with pytest.raises(OAuthAccountNotLinkableError):
            await self._verified_sign_in(test_db_session, provider, email)
        assert await self._link_count(test_db_session, provider) == 0

    async def test_email_link_refused_for_approved_unverified_account(
        self, client, test_db_session
    ):
        """Approving a self-registration activates it without verifying its
        address, so it still does not link by email."""
        from app.modules.admin.service import AdminService
        from app.modules.auth.oauth.service import OAuthAccountNotLinkableError

        email = f"approved-{uuid.uuid4().hex[:6]}@example.com"
        user_id = await self._self_register(test_db_session, email)
        await AdminService(test_db_session).approve_user(user_id, "viewer")
        provider = await self._create_test_provider(test_db_session)
        await test_db_session.commit()

        with pytest.raises(OAuthAccountNotLinkableError):
            await self._verified_sign_in(test_db_session, provider, email)
        assert await self._link_count(test_db_session, provider) == 0

    async def test_email_link_refused_for_inactive_verified_account(
        self, client, test_db_session
    ):
        from app.modules.auth.models import User
        from app.modules.auth.oauth.service import OAuthAccountInactiveError

        email = f"deactivated-{uuid.uuid4().hex[:6]}@example.com"
        test_db_session.add(
            User(
                username=f"deactivated-{uuid.uuid4().hex[:6]}",
                email=email,
                is_active=False,
                status="deactivated",
                email_verified=True,
            )
        )
        provider = await self._create_test_provider(test_db_session)
        await test_db_session.commit()

        with pytest.raises(OAuthAccountInactiveError):
            await self._verified_sign_in(test_db_session, provider, email)
        assert await self._link_count(test_db_session, provider) == 0

    async def test_admin_created_account_links_by_email(self, client, test_db_session):
        """An account an admin created for someone links on their first SSO
        sign-in."""
        from app.modules.admin.service import AdminService

        email = f"admin-made-{uuid.uuid4().hex[:6]}@example.com"
        created = await AdminService(test_db_session).create_user(
            username=f"admin-made-{uuid.uuid4().hex[:6]}",
            password="Password-1234",
            email=email,
        )
        provider = await self._create_test_provider(test_db_session)
        await test_db_session.commit()

        user = await self._verified_sign_in(test_db_session, provider, email)
        await test_db_session.commit()

        assert user.id == created.id
        assert await self._link_count(test_db_session, provider) == 1

    async def test_admin_entered_email_links_an_approved_account(
        self, client, test_db_session
    ):
        """An admin setting an approved account's address vouches for it the
        way creating the account does."""
        from app.modules.admin.schemas import UserUpdate
        from app.modules.admin.service import AdminService

        user_id = await self._self_register(
            test_db_session, f"typo-{uuid.uuid4().hex[:6]}@example.com"
        )
        admin = AdminService(test_db_session)
        await admin.approve_user(user_id, "viewer")
        email = f"corrected-{uuid.uuid4().hex[:6]}@example.com"
        await admin.update_user_with_snapshot(user_id, UserUpdate(email=email))
        provider = await self._create_test_provider(test_db_session)
        await test_db_session.commit()

        user = await self._verified_sign_in(test_db_session, provider, email)

        assert user.id == user_id

    async def test_returning_user_refused_when_account_inactive(
        self, client, test_db_session
    ):
        from app.modules.auth.models import User
        from app.modules.auth.oauth.service import (
            OAuthAccountInactiveError,
            find_or_create_oauth_user,
        )

        provider = await self._create_test_provider(test_db_session)
        await test_db_session.commit()
        userinfo = {
            "sub": f"returning-{uuid.uuid4().hex[:8]}",
            "email": f"returning-{uuid.uuid4().hex[:6]}@example.com",
            "email_verified": True,
            "name": "Returning User",
        }
        user = await find_or_create_oauth_user(test_db_session, provider, userinfo, {})
        await test_db_session.commit()
        await test_db_session.execute(
            update(User)
            .where(User.id == user.id)
            .values(status="deactivated", is_active=False)
        )
        await test_db_session.commit()

        with pytest.raises(OAuthAccountInactiveError):
            await find_or_create_oauth_user(test_db_session, provider, userinfo, {})

    async def test_unverified_email_no_collision_creates_user_without_email(
        self, client, test_db_session
    ):
        """When no local user has the unverified email,
        create the new user without claiming that email (set email=None).
        Allows IdPs that don't set email_verified to still be usable for
        net-new accounts without the auto-link risk."""
        from app.modules.auth.oauth.service import find_or_create_oauth_user

        provider = await self._create_test_provider(test_db_session)
        await test_db_session.commit()

        # No local user with this email.
        new_email = f"newuser-h30-{uuid.uuid4().hex[:6]}@example.com"
        userinfo = {
            "sub": "h30-new-user-sub",
            "email": new_email,
            # email_verified intentionally omitted
            "name": "New User No Verification",
        }
        user = await find_or_create_oauth_user(test_db_session, provider, userinfo, {})
        await test_db_session.commit()

        assert user is not None
        # The user is created but does NOT claim the unverified email.
        assert user.email is None, (
            f"H-30: expected email=None but got {user.email!r} — the "
            "validator allowed an unverified email to be claimed."
        )

    async def test_existing_oauth_link_returns_user(self, client, test_db_session):
        """Returning OAuth user with existing link returns the linked user directly."""
        from app.modules.auth.oauth.service import find_or_create_oauth_user

        provider = await self._create_test_provider(test_db_session)
        await test_db_session.commit()

        userinfo = {
            "sub": f"returning-sub-{uuid.uuid4().hex[:6]}",
            "email": f"returning-{uuid.uuid4().hex[:6]}@example.com",
            "name": "Returning User",
        }

        # First login creates user
        user1 = await find_or_create_oauth_user(test_db_session, provider, userinfo, {})
        await test_db_session.commit()

        # Second login returns same user
        user2 = await find_or_create_oauth_user(test_db_session, provider, userinfo, {})
        await test_db_session.commit()

        assert user1.id == user2.id

    @pytest.mark.parametrize(
        "claims",
        [
            {},
            {"sub": None},
            {"sub": ""},
            {"sub": "   "},
            {"sub": True},
            {"sub": 1.5},
            {"sub": ["a"]},
            {"sub": {"id": "a"}},
        ],
        ids=["missing", "null", "empty", "blank", "bool", "float", "list", "dict"],
    )
    async def test_identity_without_a_usable_subject_is_refused(
        self, client, test_db_session, claims
    ):
        """A subject that is missing, blank or neither text nor an integer gets no user and no link."""
        from app.modules.auth.models import User
        from app.modules.auth.oauth.service import (
            OAuthSubjectMissingError,
            find_or_create_oauth_user,
        )

        provider = await self._create_test_provider(test_db_session)
        await test_db_session.commit()
        email = f"nosub-{uuid.uuid4().hex[:6]}@example.com"

        with pytest.raises(OAuthSubjectMissingError):
            await find_or_create_oauth_user(
                test_db_session,
                provider,
                {**claims, "email": email, "email_verified": True},
                {},
            )

        assert await self._link_count(test_db_session, provider) == 0
        created = await test_db_session.execute(
            select(User.id).where(User.email == email)
        )
        assert created.first() is None

    @pytest.mark.parametrize(
        ("provider_overrides", "claims"),
        [
            ({}, {"sub": "a" * 255 + " "}),
            ({}, {"sub": "a" * 256}),
            (
                {
                    "provider_type": "microsoft",
                    "discovery_url": (
                        "https://login.microsoftonline.com/common/v2.0/"
                        ".well-known/openid-configuration"
                    ),
                },
                {"sub": "a" * 247, "tid": "t" * 8},
            ),
        ],
        ids=["trailing-space", "plain", "tenant-prefix"],
    )
    async def test_subject_key_longer_than_the_link_column_is_refused(
        self, client, test_db_session, provider_overrides, claims
    ):
        """A 256-character link key, tenant prefix included, is refused with no link written."""
        from app.modules.auth.oauth.service import (
            OAuthSubjectMissingError,
            find_or_create_oauth_user,
        )

        provider = await self._create_test_provider(
            test_db_session, **provider_overrides
        )
        await test_db_session.commit()

        with pytest.raises(OAuthSubjectMissingError):
            await find_or_create_oauth_user(
                test_db_session,
                provider,
                {
                    **claims,
                    "email": f"long-{uuid.uuid4().hex[:6]}@example.com",
                    "email_verified": True,
                },
                {},
            )
        assert await self._link_count(test_db_session, provider) == 0

    async def test_full_length_subject_links_and_matches_only_itself(
        self, client, test_db_session
    ):
        """A 255-character subject links and signs in again; the same subject plus a space does not reach it."""
        from app.modules.auth.oauth.service import (
            OAuthSubjectMissingError,
            find_or_create_oauth_user,
        )

        provider = await self._create_test_provider(test_db_session)
        await test_db_session.commit()
        subject = "a" * 255
        userinfo = {
            "sub": subject,
            "email": f"full-{uuid.uuid4().hex[:6]}@example.com",
            "email_verified": True,
        }

        created = await find_or_create_oauth_user(
            test_db_session, provider, userinfo, {}
        )
        await test_db_session.commit()
        returning = await find_or_create_oauth_user(
            test_db_session, provider, userinfo, {}
        )
        await test_db_session.commit()
        assert returning.id == created.id

        with pytest.raises(OAuthSubjectMissingError):
            await find_or_create_oauth_user(
                test_db_session,
                provider,
                {
                    "sub": subject + " ",
                    "email": f"other-{uuid.uuid4().hex[:6]}@example.com",
                    "email_verified": True,
                },
                {},
            )
        assert await self._link_count(test_db_session, provider) == 1

    async def test_integer_subject_links_as_its_text_and_signs_in_again(
        self, client, test_db_session
    ):
        """An integer subject links as its decimal text, and the same integer later returns that account."""
        from app.modules.auth.oauth.models import OAuthAccount
        from app.modules.auth.oauth.service import find_or_create_oauth_user

        provider = await self._create_test_provider(test_db_session)
        await test_db_session.commit()
        userinfo = {
            "sub": 12345,
            "email": f"intsub-{uuid.uuid4().hex[:6]}@example.com",
            "email_verified": True,
        }

        created = await find_or_create_oauth_user(
            test_db_session, provider, userinfo, {}
        )
        await test_db_session.commit()
        returning = await find_or_create_oauth_user(
            test_db_session, provider, userinfo, {}
        )
        await test_db_session.commit()

        assert returning.id == created.id
        subjects = await test_db_session.execute(
            select(OAuthAccount.subject).where(OAuthAccount.provider_id == provider.id)
        )
        assert subjects.scalars().all() == ["12345"]

    @pytest.mark.parametrize(
        ("claims", "stored_subject"),
        [({}, ""), ({"sub": None}, "None"), ({"sub": "   "}, "   ")],
        ids=["missing", "null", "blank"],
    )
    async def test_identity_without_a_subject_never_reaches_a_linked_account(
        self, client, test_db_session, claims, stored_subject
    ):
        """A link stored under a blank or null-derived subject is not matched by a later subject-less sign-in."""
        from app.modules.auth.models import User
        from app.modules.auth.oauth.models import OAuthAccount
        from app.modules.auth.oauth.service import (
            OAuthSubjectMissingError,
            find_or_create_oauth_user,
        )

        provider = await self._create_test_provider(test_db_session)
        suffix = uuid.uuid4().hex[:6]
        first = User(
            username=f"first-{suffix}",
            email=f"first-{suffix}@example.com",
            email_verified=True,
            auth_provider="oauth",
        )
        test_db_session.add(first)
        await test_db_session.flush()
        test_db_session.add(
            OAuthAccount(
                provider_id=provider.id, user_id=first.id, subject=stored_subject
            )
        )
        await test_db_session.commit()

        with pytest.raises(OAuthSubjectMissingError):
            await find_or_create_oauth_user(
                test_db_session,
                provider,
                {
                    **claims,
                    "email": f"second-{suffix}@example.com",
                    "email_verified": True,
                },
                {},
            )
        assert await self._link_count(test_db_session, provider) == 1

    async def test_group_role_mapping_community_uses_default_role(
        self, client, test_db_session
    ):
        """Community: Group mapping present in DB is IGNORED; default_role applied.

        Provider is seeded via direct ORM (NOT _create_test_provider) to bypass
        the new schema validator and simulate a legacy/direct-DB row.
        This tests the service-layer defense-in-depth gate.
        """
        from app.modules.auth.oauth.models import OAuthProvider
        from app.modules.auth.oauth.service import find_or_create_oauth_user
        from app.modules.auth.oauth.encryption import encrypt_secret

        suffix = uuid.uuid4().hex[:6]
        provider = OAuthProvider(
            slug=f"grp-community-{suffix}",
            display_name="Group Community Provider",
            provider_type="oidc",
            discovery_url="https://idp.example.com/.well-known/openid-configuration",
            client_id=f"client-{suffix}",
            client_secret_encrypted=encrypt_secret("test-secret"),
            scopes="openid profile email",
            default_role="viewer",
            group_claim="groups",
            group_role_mapping={"admins": "admin", "editors": "editor"},
            enabled=True,
        )
        test_db_session.add(provider)
        await test_db_session.flush()
        await test_db_session.commit()

        userinfo = {
            "sub": f"group-community-sub-{uuid.uuid4().hex[:6]}",
            "email": f"groupcommunity-{uuid.uuid4().hex[:6]}@example.com",
            "name": "Group Community User",
            "groups": ["admins", "other-group"],
        }
        user = await find_or_create_oauth_user(test_db_session, provider, userinfo, {})
        await test_db_session.commit()

        # In community, mapping is ignored — must get default_role ("viewer"), NOT "admin"
        role_names = {r.name for r in user.roles}
        assert "viewer" in role_names
        assert "admin" not in role_names

    async def test_group_role_mapping_enterprise_applies_mapping(
        self, client, test_db_session
    ):
        """Enterprise: Group claims in userinfo map to GeoLens roles.

        Initialises enterprise edition so _resolve_role() is invoked.
        Provider is seeded via direct ORM to bypass the schema validator
        (which would also accept in enterprise, but ORM is cleaner for isolation).
        """
        from app.core.edition import init_edition
        from app.modules.auth.oauth.models import OAuthProvider
        from app.modules.auth.oauth.service import find_or_create_oauth_user
        from app.modules.auth.oauth.encryption import encrypt_secret

        init_edition(["enterprise"])

        suffix = uuid.uuid4().hex[:6]
        provider = OAuthProvider(
            slug=f"grp-enterprise-{suffix}",
            display_name="Group Enterprise Provider",
            provider_type="oidc",
            discovery_url="https://idp.example.com/.well-known/openid-configuration",
            client_id=f"client-{suffix}",
            client_secret_encrypted=encrypt_secret("test-secret"),
            scopes="openid profile email",
            default_role="viewer",
            group_claim="groups",
            group_role_mapping={"admins": "admin", "editors": "editor"},
            enabled=True,
        )
        test_db_session.add(provider)
        await test_db_session.flush()
        await test_db_session.commit()

        userinfo = {
            "sub": f"group-enterprise-sub-{uuid.uuid4().hex[:6]}",
            "email": f"groupenterprise-{uuid.uuid4().hex[:6]}@example.com",
            "name": "Group Enterprise User",
            "groups": ["admins", "other-group"],
        }
        user = await find_or_create_oauth_user(test_db_session, provider, userinfo, {})
        await test_db_session.commit()

        # In enterprise, mapping is applied — "admins" group maps to "admin" role
        role_names = {r.name for r in user.roles}
        assert "admin" in role_names

    async def test_username_collision_handled(self, client, test_db_session):
        """Auto-generated username handles collisions by appending random suffix."""
        from app.modules.auth.models import User
        from app.modules.auth.oauth.service import find_or_create_oauth_user
        from app.modules.auth.providers.local import hash_password

        # Create a user with the username that would be derived from email
        base_username = f"collision-{uuid.uuid4().hex[:4]}"
        existing = User(
            username=base_username,
            password_hash=hash_password("pass"),
            is_active=True,
            status="active",
        )
        test_db_session.add(existing)
        await test_db_session.flush()

        provider = await self._create_test_provider(test_db_session)
        await test_db_session.commit()

        userinfo = {
            "sub": f"collision-sub-{uuid.uuid4().hex[:6]}",
            "email": f"{base_username}@example.com",
            "email_verified": True,  # Required so email drives username
            "name": "Collision User",
        }
        user = await find_or_create_oauth_user(test_db_session, provider, userinfo, {})
        await test_db_session.commit()

        # Should have created a new user with a suffixed username
        assert user.id != existing.id
        assert user.username.startswith(base_username)
        assert len(user.username) > len(base_username)


# ---------------------------------------------------------------------------
# Schema-validator gate tests
# ---------------------------------------------------------------------------


class TestIdpRoleMappingGate:
    """Schema-layer gate: OAuthProviderCreate/Update reject IdP mapping in community.

    Edition state is reset before/after every test by the module-level
    _clean_edition autouse fixture.
    """

    def _create_payload(self, **overrides):
        """Base community-safe create payload."""
        import uuid as _uuid

        suffix = _uuid.uuid4().hex[:6]
        return (
            dict(
                slug=f"gate-test-{suffix}",
                display_name="Gate Test Provider",
                provider_type="oidc",
                discovery_url="https://idp.example.com/.well-known/openid-configuration",
                client_id=f"client-{suffix}",
                client_secret="test-secret",
                enabled=True,
            )
            | overrides
        )

    def test_create_rejects_group_claim_in_community(self):
        """OAuthProviderCreate raises ValueError for group_claim in community edition."""
        import pytest as _pytest
        from pydantic import ValidationError
        from app.modules.auth.oauth.schemas import OAuthProviderCreate

        with _pytest.raises(ValidationError) as exc_info:
            OAuthProviderCreate(**self._create_payload(group_claim="groups"))

        assert "Group-based role mapping requires the enterprise overlay" in str(
            exc_info.value
        )

    def test_create_rejects_group_role_mapping_in_community(self):
        """OAuthProviderCreate raises ValueError for non-empty group_role_mapping in community."""
        import pytest as _pytest
        from pydantic import ValidationError
        from app.modules.auth.oauth.schemas import OAuthProviderCreate

        with _pytest.raises(ValidationError) as exc_info:
            OAuthProviderCreate(
                **self._create_payload(group_role_mapping={"admins": "admin"})
            )

        assert "Group-based role mapping requires the enterprise overlay" in str(
            exc_info.value
        )

    def test_create_accepts_group_mapping_in_enterprise(self):
        """OAuthProviderCreate accepts group_claim + group_role_mapping in enterprise."""
        from app.core.edition import init_edition
        from app.modules.auth.oauth.schemas import OAuthProviderCreate

        init_edition(["enterprise"])

        schema = OAuthProviderCreate(
            **self._create_payload(
                group_claim="groups",
                group_role_mapping={"admins": "admin"},
            )
        )
        assert schema.group_claim == "groups"
        assert schema.group_role_mapping == {"admins": "admin"}

    def test_update_rejects_group_role_mapping_in_community(self):
        """OAuthProviderUpdate raises ValueError for non-empty group_role_mapping in community."""
        import pytest as _pytest
        from pydantic import ValidationError
        from app.modules.auth.oauth.schemas import OAuthProviderUpdate

        with _pytest.raises(ValidationError) as exc_info:
            OAuthProviderUpdate(group_role_mapping={"admins": "admin"})

        assert "Group-based role mapping requires the enterprise overlay" in str(
            exc_info.value
        )

    def test_create_with_empty_mapping_allowed_in_community(self):
        """Empty group_role_mapping ({}) is accepted in community (clear-mapping carve-out)."""
        from app.modules.auth.oauth.schemas import OAuthProviderCreate

        schema = OAuthProviderCreate(**self._create_payload(group_role_mapping={}))
        assert schema.group_role_mapping == {}

    def test_update_with_none_group_claim_allowed_in_community(self):
        """group_claim=None (default) in OAuthProviderUpdate is accepted in community."""
        from app.modules.auth.oauth.schemas import OAuthProviderUpdate

        # No group_claim set — should not raise
        schema = OAuthProviderUpdate(display_name="Updated Name")
        assert schema.group_claim is None


class TestOAuthLoginEndpoint:
    """Test the GET /auth/oauth/{slug}/login endpoint."""

    async def test_oauth_login_redirect(
        self, client, client_session, _ensure_public_app_url
    ):
        """Login endpoint returns redirect to IdP.

        Uses client_session (shares client's
        override_get_db factory) so commit() is immediately visible to
        the subsequent client.get(...) under -n 4 / -n auto. The
        _ensure_public_app_url fixture pins settings.public_app_url so
        the test is self-contained regardless of test order (the OAuth
        for_external_use=True path refuses request-origin fallback because
        it requires an explicit URL).
        """
        from app.modules.auth.oauth.schemas import OAuthProviderCreate
        from app.modules.auth.oauth.service import create_provider

        suffix = uuid.uuid4().hex[:6]
        data = OAuthProviderCreate(
            slug=f"login-test-{suffix}",
            display_name="Login Test",
            provider_type="oidc",
            client_id=f"client-{suffix}",
            client_secret="test-secret",
            authorize_url="https://idp.example.com/authorize",
            token_url="https://idp.example.com/token",
            userinfo_url="https://idp.example.com/userinfo",
            enabled=True,
        )
        await create_provider(client_session, data)
        await client_session.commit()

        # The synthetic *.example.com IdP intentionally has no DNS record;
        # endpoint/transport security is covered in test_oauth_destination_security.
        with patch("app.modules.auth.oauth.router.validate_provider_server_endpoints"):
            resp = await client.get(
                f"/auth/oauth/login-test-{suffix}/login?nonce={'n' * 43}",
                follow_redirects=False,
            )
        # Should redirect (302/307) to the IdP authorize URL
        assert resp.status_code in (302, 307)
        location = resp.headers.get("location", "")
        assert "idp.example.com/authorize" in location
        # PKCE: should contain code_challenge param
        assert "code_challenge" in location

    async def test_oauth_login_saml_provider_is_not_found(
        self, client, client_session, _ensure_public_app_url
    ):
        """A SAML row has no OAuth endpoints, so the OAuth login route is a 404."""
        from app.modules.auth.oauth.encryption import encrypt_secret
        from app.modules.auth.oauth.models import OAuthProvider

        slug = f"saml-login-{uuid.uuid4().hex[:6]}"
        client_session.add(
            OAuthProvider(
                slug=slug,
                display_name="SAML Test",
                provider_type="saml",
                client_id="saml-no-client-id",
                client_secret_encrypted=encrypt_secret("saml-no-client-secret"),
                enabled=True,
            )
        )
        await client_session.commit()

        resp = await client.get(
            f"/auth/oauth/{slug}/login?nonce={'n' * 43}", follow_redirects=False
        )
        assert resp.status_code == 404

    async def test_oauth_login_not_found(self, client):
        """Login with nonexistent provider returns 404."""
        resp = await client.get(
            f"/auth/oauth/nonexistent-provider/login?nonce={'n' * 43}",
            follow_redirects=False,
        )
        assert resp.status_code == 404

    async def test_hosted_login_and_callback_stay_on_validated_tenant_host(
        self,
        test_db_session,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """Hosted OAuth never falls back to fleet-global PUBLIC_* URLs."""
        from app.core.config import settings
        from app.core.db.tenant_session import current_tenant_var
        from app.modules.auth.oauth import router as oauth_router

        tenant_id = str(uuid.uuid4())
        monkeypatch.setattr(settings, "geolens_tenancy_mode", "multi_tenant")
        monkeypatch.setattr(settings, "public_app_url", "https://fleet.example.test")
        monkeypatch.setattr(
            settings, "public_api_url", "https://api.fleet.example.test"
        )

        def tenant_request(path: str) -> Request:
            request = Request(
                {
                    "type": "http",
                    "method": "GET",
                    "scheme": "https",
                    "server": ("tenant-a.example.test", 443),
                    "path": path,
                    "root_path": "/api",
                    "headers": [(b"host", b"tenant-a.example.test")],
                    "query_string": b"",
                    "session": {},
                }
            )
            request.state.tenant_id = tenant_id
            request.state.tenant_public_origin = "https://tenant-a.example.test"
            return request

        oauth_client = MagicMock()
        oauth_client.authorize_redirect = AsyncMock(
            side_effect=lambda _request, redirect_uri, **_kwargs: RedirectResponse(
                f"https://idp.example.test?redirect_uri={redirect_uri}"
            )
        )
        context_token = current_tenant_var.set(tenant_id)
        try:
            with (
                patch.object(
                    oauth_router,
                    "build_oauth_client",
                    AsyncMock(return_value=(oauth_client, MagicMock())),
                ),
                patch.object(oauth_router, "audit_emit", AsyncMock()),
            ):
                await oauth_router.oauth_login(
                    "tenant-oidc",
                    tenant_request("/auth/oauth/tenant-oidc/login"),
                    test_db_session,
                    nonce="n" * 43,
                )

            redirect_uri = oauth_client.authorize_redirect.await_args.args[1]
            assert redirect_uri == (
                "https://tenant-a.example.test/api/auth/oauth/tenant-oidc/callback"
            )

            with (
                patch.object(
                    oauth_router,
                    "build_oauth_client",
                    AsyncMock(side_effect=RuntimeError("provider failure")),
                ),
                patch.object(oauth_router, "audit_emit", AsyncMock()),
            ):
                callback = await oauth_router.oauth_callback(
                    "tenant-oidc",
                    tenant_request("/auth/oauth/tenant-oidc/callback"),
                    test_db_session,
                )
        finally:
            current_tenant_var.reset(context_token)

        assert callback.status_code == 302
        assert callback.headers["location"].startswith(
            "https://tenant-a.example.test/oauth/callback#error=oauth_failed"
        )
        assert "fleet.example.test" not in callback.headers["location"]


class TestOAuthCallbackCSRF:
    """Test that OAuth callback rejects invalid state/code parameters."""

    async def test_callback_missing_state_returns_error(
        self, client, client_session, _ensure_public_app_url
    ):
        """OAuth callback with no state/code params returns error redirect, not account takeover.

        Uses client_session (shares client's
        override_get_db factory) so commit() is immediately visible to
        the subsequent client.get(...) under -n 4 / -n auto. The
        _ensure_public_app_url fixture pins settings.public_app_url so
        the test is self-contained regardless of test order.
        """
        from app.modules.auth.oauth.schemas import OAuthProviderCreate
        from app.modules.auth.oauth.service import create_provider

        suffix = uuid.uuid4().hex[:6]
        await create_provider(
            client_session,
            OAuthProviderCreate(
                slug=f"csrf-test-{suffix}",
                display_name="CSRF Test",
                provider_type="oidc",
                client_id=f"client-{suffix}",
                client_secret="test-secret",
                authorize_url="https://idp.example.com/authorize",
                token_url="https://idp.example.com/token",
                userinfo_url="https://idp.example.com/userinfo",
                enabled=True,
            ),
        )
        await client_session.commit()

        # Call callback with no state/code — should error, not create a session
        with patch("app.modules.auth.oauth.router.validate_provider_server_endpoints"):
            resp = await client.get(
                f"/auth/oauth/csrf-test-{suffix}/callback",
                follow_redirects=False,
            )
        # The callback catches exceptions and redirects with error fragment
        assert resp.status_code == 302
        location = resp.headers.get("location", "")
        assert "error" in location

    async def test_callback_invalid_code_returns_error(
        self, client, client_session, _ensure_public_app_url
    ):
        """OAuth callback with an invalid authorization code returns error redirect.

        Uses client_session (shares client's
        override_get_db factory) so commit() is immediately visible to
        the subsequent client.get(...) under -n 4 / -n auto. The
        _ensure_public_app_url fixture pins settings.public_app_url so
        the test is self-contained regardless of test order.
        """
        from app.modules.auth.oauth.schemas import OAuthProviderCreate
        from app.modules.auth.oauth.service import create_provider

        suffix = uuid.uuid4().hex[:6]
        await create_provider(
            client_session,
            OAuthProviderCreate(
                slug=f"badcode-test-{suffix}",
                display_name="Bad Code Test",
                provider_type="oidc",
                client_id=f"client-{suffix}",
                client_secret="test-secret",
                authorize_url="https://idp.example.com/authorize",
                token_url="https://idp.example.com/token",
                userinfo_url="https://idp.example.com/userinfo",
                enabled=True,
            ),
        )
        await client_session.commit()

        # Call callback with bogus code and state — should error
        with patch("app.modules.auth.oauth.router.validate_provider_server_endpoints"):
            resp = await client.get(
                f"/auth/oauth/badcode-test-{suffix}/callback?code=bogus&state=malicious",
                follow_redirects=False,
            )
        assert resp.status_code == 302
        location = resp.headers.get("location", "")
        assert "error" in location


class TestOAuthProvidersEndpoint:
    """Test the GET /auth/oauth/providers endpoint."""

    async def test_list_enabled_providers(self, client, test_db_session):
        """Only enabled providers are returned."""
        from app.modules.auth.oauth.schemas import OAuthProviderCreate
        from app.modules.auth.oauth.service import create_provider

        suffix = uuid.uuid4().hex[:6]
        # Create enabled
        await create_provider(
            test_db_session,
            OAuthProviderCreate(
                slug=f"pub-enabled-{suffix}",
                display_name="Enabled Pub",
                provider_type="google",
                client_id=f"pub-en-{suffix}",
                client_secret="secret",
                enabled=True,
            ),
        )
        # Create disabled
        await create_provider(
            test_db_session,
            OAuthProviderCreate(
                slug=f"pub-disabled-{suffix}",
                display_name="Disabled Pub",
                provider_type="microsoft",
                client_id=f"pub-dis-{suffix}",
                client_secret="secret",
                enabled=False,
            ),
        )
        await test_db_session.commit()

        resp = await client.get("/auth/oauth/providers/")
        assert resp.status_code == 200
        data = resp.json()
        slugs = {p["slug"] for p in data}
        assert f"pub-enabled-{suffix}" in slugs
        assert f"pub-disabled-{suffix}" not in slugs
        # Each item should only have slug, display_name, provider_type
        for p in data:
            assert set(p.keys()) == {"slug", "display_name", "provider_type"}

    @pytest.mark.parametrize("enterprise", [False, True])
    async def test_saml_providers_listed_only_in_enterprise(
        self, client, test_db_session, monkeypatch, enterprise
    ):
        from app.modules.auth.oauth.models import OAuthProvider

        slug = f"pub-saml-{uuid.uuid4().hex[:6]}"
        test_db_session.add(
            OAuthProvider(
                slug=slug,
                display_name="Saml Pub",
                provider_type="saml",
                client_id="unused",
                client_secret_encrypted="unused",
                enabled=True,
            )
        )
        await test_db_session.commit()
        monkeypatch.setattr(
            "app.modules.auth.oauth.sign_in_methods.is_enterprise", lambda: enterprise
        )

        resp = await client.get("/auth/oauth/providers/")
        assert resp.status_code == 200
        assert (slug in {p["slug"] for p in resp.json()}) is enterprise


async def test_callback_issues_no_session_to_an_inactive_account(
    client, test_db_session, monkeypatch
):
    """A returning SSO identity whose account was deactivated gets a named
    refusal: no tokens, no staged session and a failure audit row."""
    from app.modules.audit.models import AuditLog
    from app.modules.auth.models import RefreshToken, User
    from app.modules.auth.oauth.models import OAuthAccount
    from app.modules.auth.oauth.schemas import OAuthProviderCreate
    from app.modules.auth.oauth.service import create_provider
    from tests.test_sso_sign_in_exchange import Browser, _idp_app, _pin_public_urls

    _pin_public_urls(monkeypatch, "http://app.test", "http://api.test/api")
    suffix = uuid.uuid4().hex[:6]
    provider = await create_provider(
        test_db_session,
        OAuthProviderCreate(
            slug=f"inactive-{suffix}",
            display_name="Inactive Account Provider",
            provider_type="oidc",
            discovery_url="https://idp.example.com/.well-known/openid-configuration",
            client_id=f"client-{suffix}",
            client_secret="test-secret",
            enabled=True,
            default_role="viewer",
        ),
    )
    user = User(
        username=f"inactive-{suffix}",
        email=f"inactive-{suffix}@example.com",
        status="deactivated",
        is_active=False,
        email_verified=True,
        auth_provider="oauth",
    )
    test_db_session.add(user)
    await test_db_session.flush()
    subject = f"inactive-sub-{suffix}"
    test_db_session.add(
        OAuthAccount(provider_id=provider.id, user_id=user.id, subject=subject)
    )
    await test_db_session.commit()

    idp = _idp_app()
    idp.fetch_access_token = AsyncMock(
        return_value={
            "access_token": "idp",
            "token_type": "bearer",
            "userinfo": {
                "sub": subject,
                "email": user.email,
                "email_verified": True,
            },
        }
    )
    client.cookies.clear()
    browser = Browser(client)
    with patch(
        "app.modules.auth.oauth.router.build_oauth_client",
        AsyncMock(return_value=(idp, provider)),
    ):
        started = await browser.request(
            "GET", f"/auth/oauth/sso/login?nonce={'n' * 43}", follow_redirects=False
        )
        assert started.status_code == 302, started.text
        state = parse_qs(urlsplit(started.headers["location"]).query)["state"][0]
        response = await browser.request(
            "GET",
            f"/auth/oauth/sso/callback?code=idp-code&state={state}",
            follow_redirects=False,
        )

    assert response.status_code == 302
    fragment = parse_qs(urlsplit(response.headers["location"]).fragment)
    assert fragment["error"] == ["account_inactive"]
    assert "token" not in fragment and "code" not in fragment
    sessions = await test_db_session.execute(
        select(RefreshToken.id).where(RefreshToken.user_id == user.id)
    )
    assert sessions.first() is None
    correlation_id = fragment["correlation_id"][0]
    outcomes = (
        await test_db_session.execute(
            select(AuditLog.action, AuditLog.details["outcome"].astext).where(
                AuditLog.details["correlation_id"].astext == correlation_id
            )
        )
    ).all()
    assert ("oauth.login.failure", "account_inactive") in outcomes
    assert not any(action == "oauth.login.success" for action, _ in outcomes)


@pytest.mark.parametrize(
    "claims",
    [{}, {"sub": None}, {"sub": ""}, {"sub": "   "}],
    ids=["missing", "null", "empty", "blank"],
)
async def test_callback_refuses_userinfo_without_a_subject(
    client, test_db_session, monkeypatch, claims
):
    """A UserInfo-only sign-in with no usable subject redirects with oauth_failed and creates no user, link or session."""
    from app.modules.audit.models import AuditLog
    from app.modules.auth.models import User
    from app.modules.auth.oauth import service as oauth_service
    from app.modules.auth.oauth.models import OAuthAccount
    from app.modules.auth.oauth.schemas import OAuthProviderCreate
    from app.modules.auth.oauth.service import create_provider
    from tests.test_sso_sign_in_exchange import Browser, _idp_app, _pin_public_urls

    monkeypatch.setattr(
        oauth_service.REGISTRATION_ENABLED,
        "get_uncached",
        AsyncMock(return_value=True),
    )
    _pin_public_urls(monkeypatch, "http://app.test", "http://api.test/api")
    suffix = uuid.uuid4().hex[:6]
    provider = await create_provider(
        test_db_session,
        OAuthProviderCreate(
            slug=f"nosub-{suffix}",
            display_name="No Subject Provider",
            provider_type="oidc",
            discovery_url="https://idp.example.com/.well-known/openid-configuration",
            client_id=f"client-{suffix}",
            client_secret="test-secret",
            enabled=True,
            default_role="viewer",
        ),
    )
    await test_db_session.commit()
    email = f"nosub-{suffix}@example.com"

    idp = _idp_app()
    # No ID token in the token response, so the claims come from UserInfo.
    idp.fetch_access_token = AsyncMock(
        return_value={"access_token": "idp", "token_type": "bearer"}
    )
    idp.userinfo = AsyncMock(
        return_value={**claims, "email": email, "email_verified": True}
    )
    client.cookies.clear()
    browser = Browser(client)
    with patch(
        "app.modules.auth.oauth.router.build_oauth_client",
        AsyncMock(return_value=(idp, provider)),
    ):
        started = await browser.request(
            "GET", f"/auth/oauth/sso/login?nonce={'n' * 43}", follow_redirects=False
        )
        assert started.status_code == 302, started.text
        state = parse_qs(urlsplit(started.headers["location"]).query)["state"][0]
        response = await browser.request(
            "GET",
            f"/auth/oauth/sso/callback?code=idp-code&state={state}",
            follow_redirects=False,
        )

    assert response.status_code == 302
    idp.userinfo.assert_awaited()
    fragment = parse_qs(urlsplit(response.headers["location"]).fragment)
    assert fragment["error"] == ["oauth_failed"]
    assert "token" not in fragment and "code" not in fragment
    users = await test_db_session.execute(select(User.id).where(User.email == email))
    assert users.first() is None
    links = await test_db_session.execute(
        select(OAuthAccount.id).where(OAuthAccount.provider_id == provider.id)
    )
    assert links.first() is None
    correlation_id = fragment["correlation_id"][0]
    outcomes = (
        await test_db_session.execute(
            select(AuditLog.action, AuditLog.details["outcome"].astext).where(
                AuditLog.details["correlation_id"].astext == correlation_id
            )
        )
    ).all()
    assert ("oauth.login.failure", "oauth_failed") in outcomes
    assert not any(action == "oauth.login.success" for action, _ in outcomes)
