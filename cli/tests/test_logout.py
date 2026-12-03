# SPDX-License-Identifier: Apache-2.0
"""logout credential + config teardown semantics.

Logging out of a non-default instance (via --instance / GEOLENS_INSTANCE
override) must remove ONLY that instance's stored credentials and must NOT delete
the global config.toml that points at the default instance.
"""
from __future__ import annotations

import pytest

from geolens_cli import config as _config
from geolens_cli.main import app


class TestLogoutConfigPreservation:
    @pytest.fixture(autouse=True)
    def _no_server_call(self, monkeypatch) -> None:
        monkeypatch.setattr(
            "geolens_cli.main._revoke_server_session", lambda _instance: True
        )

    def test_logout_default_instance_clears_config(
        self, runner, tmp_xdg_home, mock_keyring
    ) -> None:
        runner.invoke(app, ["login", "https://prod.example.com/api", "--token", "tok-prod"])
        assert _config.config_path().is_file()

        result = runner.invoke(app, ["logout"])
        assert result.exit_code == 0, result.output
        # Logging out of the default instance clears the global config.
        assert not _config.config_path().is_file()
        # And removes the credential (stored under the canonical /api key).
        assert mock_keyring.get(("geolens", "https://prod.example.com/api")) is None

    def test_logout_override_instance_preserves_default_config(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        monkeypatch.delenv("GEOLENS_INSTANCE", raising=False)
        monkeypatch.delenv("GEOLENS_TOKEN", raising=False)
        # Default instance is prod; we are also logged into a staging instance.
        # Both stored under their canonical /api form.
        runner.invoke(app, ["login", "https://prod.example.com/api", "--token", "tok-prod"])
        mock_keyring[("geolens", "https://staging.example.com/api")] = "tok-staging"

        # Log out of staging via --instance override.
        result = runner.invoke(
            app,
            ["--instance", "https://staging.example.com/api", "logout"],
        )
        assert result.exit_code == 0, result.output

        # The global config (default = prod) MUST survive.
        assert _config.config_path().is_file(), "global config.toml was wiped"
        cfg = _config.load_config()
        assert cfg.instance == "https://prod.example.com/api"
        # Prod credential is untouched.
        assert mock_keyring.get(("geolens", "https://prod.example.com/api")) == "tok-prod"
        # Only the staging credential was removed.
        assert mock_keyring.get(("geolens", "https://staging.example.com/api")) is None


class TestLogoutRevokesServerSession:
    _LOGOUT = "geolens.api.auth.logout_current_session_auth_logout_session_post.sync_detailed"

    def _login_with_refresh(self, runner, mock_keyring):
        from geolens_cli import auth as _auth

        runner.invoke(app, ["login", "https://prod.example.com/api", "--token", "tok"])
        _auth.store_refresh_token("https://prod.example.com/api", "refresh-1", bearer_token="tok")

    def test_logout_sends_the_refresh_token_to_the_server(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        monkeypatch.delenv("GEOLENS_TOKEN", raising=False)
        self._login_with_refresh(runner, mock_keyring)
        calls = []

        class _Resp:
            status_code = 204

        monkeypatch.setattr(self._LOGOUT, lambda **kw: calls.append(kw) or _Resp())
        result = runner.invoke(app, ["logout"])
        assert result.exit_code == 0, result.output
        assert len(calls) == 1
        assert calls[0]["body"].refresh_token == "refresh-1"
        assert "may still be active" not in result.output

    def test_logout_still_clears_local_credentials_when_server_unreachable(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        import httpx

        monkeypatch.delenv("GEOLENS_TOKEN", raising=False)
        self._login_with_refresh(runner, mock_keyring)

        def fail(**_kw):
            raise httpx.ConnectError("down")

        monkeypatch.setattr(self._LOGOUT, fail)
        result = runner.invoke(app, ["logout"])
        assert result.exit_code == 0, result.output
        assert "may still be active" in result.output
        assert mock_keyring.get(("geolens", "https://prod.example.com/api")) is None

    def test_api_key_login_makes_no_server_call(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        monkeypatch.delenv("GEOLENS_TOKEN", raising=False)
        runner.invoke(app, ["login", "https://prod.example.com/api", "--api-key", "k"])
        calls = []
        monkeypatch.setattr(self._LOGOUT, lambda **kw: calls.append(kw))
        result = runner.invoke(app, ["logout"])
        assert result.exit_code == 0, result.output
        assert calls == []

    def test_unpaired_refresh_token_is_not_used(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        from geolens_cli import auth as _auth

        monkeypatch.delenv("GEOLENS_TOKEN", raising=False)
        runner.invoke(app, ["login", "https://prod.example.com/api", "--token", "tok"])
        _auth.store_refresh_token(
            "https://prod.example.com/api", "old-refresh", bearer_token="older-tok"
        )
        calls = []

        class _Resp:
            status_code = 204

        monkeypatch.setattr(self._LOGOUT, lambda **kw: calls.append(kw) or _Resp())
        result = runner.invoke(app, ["logout"])
        assert result.exit_code == 0, result.output
        assert len(calls) == 1
        assert "body" not in calls[0]

    def test_rejected_bearer_warns(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        monkeypatch.delenv("GEOLENS_TOKEN", raising=False)
        runner.invoke(app, ["login", "https://prod.example.com/api", "--token", "tok"])

        class _Resp:
            status_code = 401

        monkeypatch.setattr(self._LOGOUT, lambda **kw: _Resp())
        result = runner.invoke(app, ["logout"])
        assert result.exit_code == 0, result.output
        assert "may still be active" in result.output

    def test_rejected_refresh_token_warns(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        monkeypatch.delenv("GEOLENS_TOKEN", raising=False)
        self._login_with_refresh(runner, mock_keyring)

        class _Resp:
            status_code = 401

        monkeypatch.setattr(self._LOGOUT, lambda **kw: _Resp())
        result = runner.invoke(app, ["logout"])
        assert result.exit_code == 0, result.output
        assert "may still be active" in result.output

    def test_unreadable_refresh_storage_still_revokes_the_bearer(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        from geolens_cli import auth as _auth

        monkeypatch.delenv("GEOLENS_TOKEN", raising=False)
        runner.invoke(app, ["login", "https://prod.example.com/api", "--token", "tok"])

        def unreadable(_instance):
            raise _auth.KeyringCredentialUnreadable("refresh", "locked")

        monkeypatch.setattr(_auth, "load_refresh_token_strict", unreadable)
        calls = []

        class _Resp:
            status_code = 204

        monkeypatch.setattr(self._LOGOUT, lambda **kw: calls.append(kw) or _Resp())
        result = runner.invoke(app, ["logout"])
        assert result.exit_code == 0, result.output
        assert len(calls) == 1
        assert "body" not in calls[0]

    def _record(self, monkeypatch, status=204):
        calls = []

        class _Resp:
            status_code = status

        monkeypatch.setattr(self._LOGOUT, lambda **kw: calls.append(kw) or _Resp())
        return calls

    def test_ambiguous_identity_skips_the_revoke_and_warns(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        monkeypatch.delenv("GEOLENS_TOKEN", raising=False)
        inst = "https://prod.example.com/api"
        mock_keyring[("geolens", inst)] = "tok"
        mock_keyring[("geolens", f"{inst}:api_key")] = "key"
        calls = self._record(monkeypatch)
        result = runner.invoke(app, ["--instance", inst, "logout"])
        assert result.exit_code == 0, result.output
        assert calls == []
        assert "did not confirm" in result.output

    def test_unreadable_marker_skips_the_revoke_and_still_cleans_up(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        from geolens_cli import auth as _auth

        monkeypatch.delenv("GEOLENS_TOKEN", raising=False)
        runner.invoke(app, ["login", "https://prod.example.com/api", "--token", "tok"])

        def bad(_instance):
            raise _auth.KeyringCredentialUnreadable("marker", "corrupt")

        monkeypatch.setattr(_auth, "_read_active_kind_marker", bad)
        calls = self._record(monkeypatch)
        result = runner.invoke(app, ["logout"])
        assert result.exit_code == 0, result.output
        assert calls == []
        assert "did not confirm" in result.output
        assert mock_keyring.get(("geolens", "https://prod.example.com/api")) is None

    def test_refresh_only_profile_is_unconfirmed_and_sends_nothing(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        from geolens_cli import auth as _auth

        monkeypatch.delenv("GEOLENS_TOKEN", raising=False)
        runner.invoke(app, ["login", "https://prod.example.com/api", "--token", "tok"])
        mock_keyring.pop(("geolens", "https://prod.example.com/api"))
        _auth.store_refresh_token(
            "https://prod.example.com/api", "orphan", bearer_token="tok"
        )
        calls = self._record(monkeypatch)
        result = runner.invoke(app, ["logout"])
        assert result.exit_code == 0, result.output
        assert calls == []
        assert "did not confirm" in result.output

    def test_json_output_carries_the_revocation_outcome(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        import json

        monkeypatch.delenv("GEOLENS_TOKEN", raising=False)
        runner.invoke(app, ["login", "https://prod.example.com/api", "--token", "tok"])
        self._record(monkeypatch, status=500)
        result = runner.invoke(app, ["--json", "logout"])
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["session_revoked"] is False

    def test_malformed_profile_data_still_logs_out_locally(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        from geolens_cli import auth as _auth

        monkeypatch.delenv("GEOLENS_TOKEN", raising=False)
        runner.invoke(app, ["login", "https://prod.example.com/api", "--token", "tok"])
        monkeypatch.setattr(
            _auth, "_read_credentials_file", lambda: {"https://prod.example.com/api": "x"}
        )
        calls = self._record(monkeypatch)
        result = runner.invoke(app, ["logout"])
        assert result.exit_code == 0, result.output
        assert calls == []
        assert "did not confirm" in result.output


class TestLogoutWithAnUnusableKeyring:
    INSTANCE = "https://prod.example.com/api"

    @pytest.fixture(autouse=True)
    def _no_server_call(self, monkeypatch) -> None:
        monkeypatch.setattr(
            "geolens_cli.main._revoke_server_session", lambda _instance: True
        )
        monkeypatch.delenv("GEOLENS_TOKEN", raising=False)
        monkeypatch.delenv("GEOLENS_API_KEY", raising=False)

    def _lock(self, monkeypatch) -> None:
        from keyring.errors import KeyringLocked

        def locked(*_a, **_k):
            raise KeyringLocked("Failed to unlock the collection!")

        monkeypatch.setattr("keyring.get_password", locked)
        monkeypatch.setattr("keyring.delete_password", locked)

    def test_locked_keyring_fails_and_keeps_the_key_for_a_retry(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        from geolens_cli import auth as _auth

        runner.invoke(app, ["login", self.INSTANCE, "--api-key", "k-secret"])
        assert mock_keyring.get(("geolens", self.INSTANCE + ":api_key")) == "k-secret"
        with monkeypatch.context() as locked:
            self._lock(locked)
            result = runner.invoke(app, ["logout"])
        assert result.exit_code != 0, result.output
        assert "Logged out" not in result.output
        assert "k-secret" not in result.output
        # The marker survives, so the key that is still stored keeps resolving
        # under it rather than through the marker-less fallback.
        assert _auth.load_active_credential_kind(self.INSTANCE) == "api_key"

        # Unlocked, the same command finishes the job.
        result = runner.invoke(app, ["--instance", self.INSTANCE, "logout"])
        assert result.exit_code == 0, result.output
        assert "k-secret" not in mock_keyring.values()
        assert _auth.resolve_active_credential(self.INSTANCE).kind == "anonymous"

    def test_delete_refused_for_an_existing_entry_fails(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        from keyring.errors import PasswordDeleteError

        runner.invoke(app, ["login", self.INSTANCE, "--api-key", "k-secret"])

        def refused(*_a, **_k):
            raise PasswordDeleteError("Can't delete password in keychain")

        monkeypatch.setattr("keyring.delete_password", refused)
        result = runner.invoke(app, ["logout"])
        assert result.exit_code != 0, result.output
        assert "Logged out" not in result.output
        assert "k-secret" in mock_keyring.values()

    def test_no_keyring_backend_still_logs_out_of_file_credentials(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        from keyring.errors import NoKeyringError

        from geolens_cli import auth as _auth

        runner.invoke(
            app, ["login", self.INSTANCE, "--api-key", "k-file", "--no-keyring"]
        )

        def no_backend(*_a, **_k):
            raise NoKeyringError("No recommended backend was available.")

        monkeypatch.setattr("keyring.get_password", no_backend)
        monkeypatch.setattr("keyring.delete_password", no_backend)
        result = runner.invoke(app, ["logout"])
        assert result.exit_code == 0, result.output
        assert _auth.resolve_active_credential(self.INSTANCE).kind == "anonymous"

    def test_file_stored_credential_logs_out_when_the_keyring_errors(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        from keyring.errors import KeyringError

        from geolens_cli import auth as _auth

        runner.invoke(
            app, ["login", self.INSTANCE, "--api-key", "k-file", "--no-keyring"]
        )

        def broken(*_a, **_k):
            raise KeyringError("Secret Service could not be initialised")

        monkeypatch.setattr("keyring.get_password", broken)
        monkeypatch.setattr("keyring.delete_password", broken)
        result = runner.invoke(app, ["logout"])
        assert result.exit_code == 0, result.output
        assert _auth.resolve_active_credential(self.INSTANCE).kind == "anonymous"

    def test_a_copy_left_after_the_keyring_delete_fails_the_logout(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        runner.invoke(app, ["login", self.INSTANCE, "--api-key", "k-secret"])
        # A chained backend deletes from one store and still answers from another.
        monkeypatch.setattr("keyring.delete_password", lambda *_a, **_k: None)
        result = runner.invoke(app, ["logout"])
        assert result.exit_code != 0, result.output
        assert "Logged out" not in result.output

    def test_a_found_entry_whose_delete_fails_refuses_even_with_a_file_marker(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        from keyring.errors import KeyringError

        from geolens_cli import auth as _auth

        runner.invoke(
            app, ["login", self.INSTANCE, "--api-key", "k-file", "--no-keyring"]
        )
        mock_keyring[("geolens", self.INSTANCE)] = "old-token"

        def refused(*_a, **_k):
            raise KeyringError("delete refused")

        monkeypatch.setattr("keyring.delete_password", refused)
        result = runner.invoke(app, ["logout"])
        assert result.exit_code != 0, result.output
        assert _auth.load_active_credential_kind(self.INSTANCE) == "api_key"

    def test_no_keyring_backend_and_no_login_is_still_a_clean_logout(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        from keyring.errors import NoKeyringError

        def no_backend(*_a, **_k):
            raise NoKeyringError("No recommended backend was available.")

        monkeypatch.setattr("keyring.get_password", no_backend)
        monkeypatch.setattr("keyring.delete_password", no_backend)
        result = runner.invoke(app, ["--instance", self.INSTANCE, "logout"])
        assert result.exit_code == 0, result.output

    def test_no_keyring_backend_refuses_when_the_marker_says_keyring(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        from keyring.errors import NoKeyringError

        from geolens_cli import auth as _auth

        runner.invoke(app, ["login", self.INSTANCE, "--api-key", "k-secret"])
        assert mock_keyring.get(("geolens", self.INSTANCE + ":api_key")) == "k-secret"

        def no_backend(*_a, **_k):
            raise NoKeyringError("No recommended backend was available.")

        monkeypatch.setattr("keyring.get_password", no_backend)
        monkeypatch.setattr("keyring.delete_password", no_backend)
        result = runner.invoke(app, ["logout"])
        assert result.exit_code != 0, result.output
        assert "Logged out" not in result.output
        assert _auth.load_active_credential_kind(self.INSTANCE) == "api_key"
