# SPDX-License-Identifier: Apache-2.0
"""Instance URLs with embedded credentials are refused; local logout still works.

httpx sends URL userinfo as Basic auth, replacing the stored credential, and
any output that names the instance would print the password. Every path that
saves or selects an instance refuses such a URL instead of using it, while
logout keeps clearing an affected profile without contacting the server.
"""

from __future__ import annotations

import json

import pytest

from geolens_cli import config as _config
from geolens_cli.main import app

CLEAN_INSTANCE = "https://geolens.example.org/api"
AFFECTED_INSTANCE = "https://probeuser:probepass@geolens.example.org/api"
AFFECTED_MIXED_CASE = "HTTPS://probeuser:probepass@geolens.example.org/api"
AFFECTED_STAGING = "https://probeuser:probepass@staging.example.org/api"
AFFECTED_URLS = [AFFECTED_INSTANCE, AFFECTED_MIXED_CASE]


@pytest.fixture(autouse=True)
def _clear_instance_env(monkeypatch) -> None:
    monkeypatch.delenv("GEOLENS_INSTANCE", raising=False)
    monkeypatch.delenv("GEOLENS_TOKEN", raising=False)


def _all_output(result) -> str:
    return "\n".join(
        part for part in (result.output, result.stdout, result.stderr) if part
    )


def _assert_no_synthetic_credentials(result) -> None:
    combined = _all_output(result)
    assert "probeuser" not in combined
    assert "probepass" not in combined
    assert "Traceback" not in combined


def _json_error(result) -> dict:
    payload = json.loads(result.stderr)
    assert payload["ok"] is False
    return payload


class TestNormalizeInstanceUrlCredentials:
    @pytest.mark.parametrize(
        "url",
        [
            "https://probeuser:probepass@geolens.example.org/api",
            "https://probeuser@geolens.example.org/api",
            "https://:probepass@geolens.example.org",
            "http://probeuser:probepass@geolens.example.org",
            "HTTPS://probeuser:probepass@geolens.example.org/api",
        ],
    )
    def test_rejects_embedded_credentials(self, url: str) -> None:
        with pytest.raises(_config.InstanceUrlWithCredentials) as excinfo:
            _config.normalize_instance_url(url)
        message = str(excinfo.value)
        assert message == _config.InstanceUrlWithCredentials.message
        assert "probeuser" not in message
        assert "probepass" not in message

    @pytest.mark.parametrize("userinfo", ["@", ":@"])
    def test_accepts_an_empty_username_and_password(self, userinfo: str) -> None:
        url = f"https://{userinfo}geolens.example.org/api"
        assert _config.normalize_instance_url(url) == url
        assert not _config.instance_url_has_credentials(url)

    def test_at_sign_outside_netloc_is_not_credentials(self) -> None:
        url = "https://geolens.example.org/api?contact=a@b.example"
        assert _config.normalize_instance_url(url) == url
        assert not _config.instance_url_has_credentials(
            "https://geolens.example.org/users/alice@example.org"
        )

    def test_without_instance_credentials_strips_userinfo(self) -> None:
        assert (
            _config.without_instance_credentials(
                "https://probeuser:probepass@geolens.example.org:8443/api"
            )
            == "https://geolens.example.org:8443/api"
        )
        assert _config.without_instance_credentials(CLEAN_INSTANCE) == CLEAN_INSTANCE


class TestLoginRejectsEmbeddedCredentials:
    @pytest.mark.parametrize("json_mode", [False, True])
    @pytest.mark.parametrize("url", AFFECTED_URLS)
    def test_rejects_credentials_without_storing(
        self, runner, tmp_xdg_home, mock_keyring, url: str, json_mode: bool
    ) -> None:
        args = ["login", url, "--token", "tok-abc"]
        if json_mode:
            args.insert(0, "--json")
        result = runner.invoke(app, args)
        assert result.exit_code == 2, result.output
        assert "username or password" in _all_output(result)
        _assert_no_synthetic_credentials(result)
        if json_mode:
            assert "username or password" in _json_error(result)["error"]
        assert not _config.config_path().exists()
        assert not _config.credentials_path().exists()
        assert mock_keyring == {}


class TestActiveInstanceRejectsEmbeddedCredentials:
    @pytest.fixture
    def _no_network(self, monkeypatch) -> None:
        def fail(**_kwargs):
            raise AssertionError("a refused instance URL must not reach the SDK")

        monkeypatch.setattr("geolens_cli.main.make_client", fail)

    def _seed_clean_profile(self, mock_keyring) -> None:
        _config.write_default_instance(CLEAN_INSTANCE, "probe")
        mock_keyring[("geolens", CLEAN_INSTANCE)] = "tok-clean"

    @pytest.mark.parametrize("json_mode", [False, True])
    @pytest.mark.parametrize("url", AFFECTED_URLS)
    def test_instance_override_is_refused_without_using_the_stored_profile(
        self, runner, tmp_xdg_home, mock_keyring, _no_network, url: str, json_mode: bool
    ) -> None:
        self._seed_clean_profile(mock_keyring)
        args = ["--instance", url, "whoami"]
        if json_mode:
            args.insert(0, "--json")
        result = runner.invoke(app, args)
        assert result.exit_code == 2, result.output
        assert "username or password" in _all_output(result)
        _assert_no_synthetic_credentials(result)
        if json_mode:
            assert "username or password" in _json_error(result)["error"]
        assert _config.config_path().is_file()
        assert mock_keyring[("geolens", CLEAN_INSTANCE)] == "tok-clean"

    @pytest.mark.parametrize("json_mode", [False, True])
    @pytest.mark.parametrize("url", AFFECTED_URLS)
    def test_environment_override_is_refused_without_using_the_stored_profile(
        self,
        runner,
        tmp_xdg_home,
        mock_keyring,
        _no_network,
        monkeypatch,
        url: str,
        json_mode: bool,
    ) -> None:
        self._seed_clean_profile(mock_keyring)
        monkeypatch.setenv("GEOLENS_INSTANCE", url)
        args = ["whoami"]
        if json_mode:
            args.insert(0, "--json")
        result = runner.invoke(app, args)
        assert result.exit_code == 2, result.output
        assert "username or password" in _all_output(result)
        _assert_no_synthetic_credentials(result)
        if json_mode:
            assert "username or password" in _json_error(result)["error"]
        assert _config.config_path().is_file()
        assert mock_keyring[("geolens", CLEAN_INSTANCE)] == "tok-clean"

    @pytest.mark.parametrize("json_mode", [False, True])
    @pytest.mark.parametrize("url", AFFECTED_URLS)
    def test_saved_profile_is_refused_and_points_to_logout(
        self, runner, tmp_xdg_home, mock_keyring, _no_network, url: str, json_mode: bool
    ) -> None:
        _config.write_default_instance(url, "probe")
        mock_keyring[("geolens", url)] = "tok-affected"
        config_before = _config.config_path().read_bytes()
        args = ["whoami"]
        if json_mode:
            args.insert(0, "--json")
        result = runner.invoke(app, args)
        assert result.exit_code == 2, result.output
        combined = _all_output(result)
        assert "username or password" in combined
        assert "geolens logout" in combined
        _assert_no_synthetic_credentials(result)
        if json_mode:
            payload = _json_error(result)
            assert "username or password" in payload["error"]
            assert "geolens logout" in payload["error"]
        assert _config.config_path().read_bytes() == config_before
        assert mock_keyring[("geolens", url)] == "tok-affected"

    def test_explicit_clean_override_resolves_with_an_affected_stored_profile(
        self, tmp_xdg_home
    ) -> None:
        from geolens_cli import output as _output
        from geolens_cli.main import AppState

        _config.write_default_instance(AFFECTED_INSTANCE, "probe")
        state = AppState(
            output=_output.Formatter(json_mode=False, quiet=True, verbose=False),
            config=_config.load_config(),
            instance_override=CLEAN_INSTANCE,
        )
        assert state.active_instance() == CLEAN_INSTANCE


class TestLogoutWithEmbeddedCredentials:
    @pytest.fixture(autouse=True)
    def _no_network(self, monkeypatch) -> None:
        def fail(*_args, **_kwargs):
            raise AssertionError(
                "logout of an affected profile must not use the network"
            )

        monkeypatch.setattr("geolens_cli.main._revoke_server_session", fail)
        monkeypatch.setattr("geolens_cli.main.make_client", fail)

    @pytest.mark.parametrize("json_mode", [False, True])
    @pytest.mark.parametrize("url", AFFECTED_URLS)
    def test_logout_clears_the_affected_profile_locally(
        self, runner, tmp_xdg_home, mock_keyring, url: str, json_mode: bool
    ) -> None:
        _config.write_default_instance(url, "probe")
        mock_keyring[("geolens", url)] = "tok-affected"
        args = ["logout"]
        if json_mode:
            args.insert(0, "--json")
        result = runner.invoke(app, args)
        assert result.exit_code == 0, result.output
        _assert_no_synthetic_credentials(result)
        assert CLEAN_INSTANCE in _all_output(result)
        assert mock_keyring.get(("geolens", url)) is None
        assert not _config.config_path().exists()
        if json_mode:
            payload = json.loads(result.stdout)
            assert payload == {
                "message": f"Logged out of {CLEAN_INSTANCE}",
                "ok": True,
                "session_revoked": False,
            }

    @pytest.mark.parametrize("scheme", ["", "https:/"])
    def test_logout_does_not_echo_a_password_in_an_override_without_a_host(
        self, runner, tmp_xdg_home, mock_keyring, scheme: str
    ) -> None:
        override = f"{scheme}probeuser:probepass@geolens.example.org"
        result = runner.invoke(app, ["--instance", override, "logout"])
        assert result.exit_code == 0, result.output
        _assert_no_synthetic_credentials(result)
        assert "the saved profile" in _all_output(result)

    @pytest.mark.parametrize("json_mode", [False, True])
    @pytest.mark.parametrize("override", [False, True])
    @pytest.mark.parametrize("authority", [":8080", "@"])
    def test_logout_does_not_echo_a_password_behind_a_port_or_empty_userinfo(
        self, runner, tmp_xdg_home, mock_keyring, authority, override, json_mode
    ) -> None:
        url = f"https://{authority}/probeuser:probepass@geolens.example.org/api"
        _config.write_default_instance(CLEAN_INSTANCE if override else url, "probe")
        mock_keyring[("geolens", url)] = "tok-affected"
        args = (["--json"] if json_mode else []) + (
            ["--instance", url] if override else []
        )
        result = runner.invoke(app, [*args, "logout"])
        assert result.exit_code == 0, result.output
        _assert_no_synthetic_credentials(result)
        assert "Logged out of the saved profile" in _all_output(result)
        assert mock_keyring.get(("geolens", url)) is None

    def test_logout_of_an_affected_override_preserves_the_clean_default(
        self, runner, tmp_xdg_home, mock_keyring
    ) -> None:
        _config.write_default_instance(CLEAN_INSTANCE, "probe")
        mock_keyring[("geolens", CLEAN_INSTANCE)] = "tok-clean"
        mock_keyring[("geolens", AFFECTED_STAGING)] = "tok-staging"
        result = runner.invoke(app, ["--instance", AFFECTED_STAGING, "logout"])
        assert result.exit_code == 0, result.output
        _assert_no_synthetic_credentials(result)
        assert "https://staging.example.org/api" in _all_output(result)
        assert mock_keyring.get(("geolens", AFFECTED_STAGING)) is None
        assert _config.config_path().is_file()
        assert _config.load_config().instance == CLEAN_INSTANCE
        assert mock_keyring[("geolens", CLEAN_INSTANCE)] == "tok-clean"

    @pytest.mark.parametrize("json_mode", [False, True])
    @pytest.mark.parametrize("url", AFFECTED_URLS)
    def test_logout_of_an_affected_api_key_profile_reports_revoked(
        self, runner, tmp_xdg_home, mock_keyring, url: str, json_mode: bool
    ) -> None:
        _config.write_default_instance(url, "probe")
        mock_keyring[("geolens", f"{url}:api_key")] = "key-affected"
        args = ["logout"]
        if json_mode:
            args.insert(0, "--json")
        result = runner.invoke(app, args)
        assert result.exit_code == 0, result.output
        _assert_no_synthetic_credentials(result)
        output = _all_output(result)
        assert CLEAN_INSTANCE in output
        assert "Sign out from the web app" not in output
        assert mock_keyring.get(("geolens", f"{url}:api_key")) is None
        assert not _config.config_path().exists()
        if json_mode:
            payload = json.loads(result.stdout)
            assert payload == {
                "message": f"Logged out of {CLEAN_INSTANCE}",
                "ok": True,
                "session_revoked": True,
            }

    def _assert_unconfirmed_logout(self, result, json_mode: bool) -> None:
        assert result.exit_code == 0, result.output
        _assert_no_synthetic_credentials(result)
        if json_mode:
            payload = json.loads(result.stdout)
            assert payload["ok"] is True
            assert payload["session_revoked"] is False
        else:
            assert "did not confirm" in _all_output(result)

    @pytest.mark.parametrize("json_mode", [False, True])
    def test_malformed_profile_section_still_clears_locally(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, json_mode: bool
    ) -> None:
        from geolens_cli import auth as _auth

        _config.write_default_instance(AFFECTED_INSTANCE, "probe")
        mock_keyring[("geolens", AFFECTED_INSTANCE)] = "tok-affected"
        monkeypatch.setattr(
            _auth,
            "_read_credentials_file",
            lambda: {AFFECTED_INSTANCE: "not-a-table"},
        )
        args = (["--json"] if json_mode else []) + ["logout"]
        result = runner.invoke(app, args)
        self._assert_unconfirmed_logout(result, json_mode)
        assert mock_keyring.get(("geolens", AFFECTED_INSTANCE)) is None
        assert not _config.config_path().exists()

    @pytest.mark.parametrize("json_mode", [False, True])
    def test_keyring_oserror_during_lookup_still_clears_locally(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, json_mode: bool
    ) -> None:
        import keyring

        _config.write_default_instance(AFFECTED_INSTANCE, "probe")
        mock_keyring[("geolens", AFFECTED_INSTANCE)] = "tok-affected"
        real_get_password = keyring.get_password
        calls = []

        def get_password(*args, **kwargs):
            calls.append(args)
            if len(calls) == 1:
                raise OSError("keyring lookup failed")
            return real_get_password(*args, **kwargs)

        monkeypatch.setattr("keyring.get_password", get_password)
        args = (["--json"] if json_mode else []) + ["logout"]
        result = runner.invoke(app, args)
        self._assert_unconfirmed_logout(result, json_mode)
        assert len(calls) > 1
        assert mock_keyring.get(("geolens", AFFECTED_INSTANCE)) is None
        assert not _config.config_path().exists()

    @pytest.mark.parametrize("json_mode", [False, True])
    def test_invalid_marker_leaves_the_session_unconfirmed(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, json_mode: bool
    ) -> None:
        from geolens_cli import auth as _auth

        _config.write_default_instance(AFFECTED_INSTANCE, "probe")
        mock_keyring[("geolens", f"{AFFECTED_INSTANCE}:api_key")] = "key-affected"
        monkeypatch.setattr(
            _auth,
            "_read_credentials_file",
            lambda: {AFFECTED_INSTANCE: {"active_kind": "unexpected"}},
        )
        args = (["--json"] if json_mode else []) + ["logout"]
        result = runner.invoke(app, args)
        self._assert_unconfirmed_logout(result, json_mode)
        assert mock_keyring.get(("geolens", f"{AFFECTED_INSTANCE}:api_key")) is None
        assert not _config.config_path().exists()

    @pytest.mark.parametrize("json_mode", [False, True])
    def test_unreadable_marker_leaves_the_session_unconfirmed(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, json_mode: bool
    ) -> None:
        from geolens_cli import auth as _auth

        _config.write_default_instance(AFFECTED_INSTANCE, "probe")
        mock_keyring[("geolens", f"{AFFECTED_INSTANCE}:api_key")] = "key-affected"

        def unreadable(_instance):
            raise _auth.KeyringCredentialUnreadable("marker", "corrupt")

        monkeypatch.setattr(_auth, "_read_active_kind_marker", unreadable)
        args = (["--json"] if json_mode else []) + ["logout"]
        result = runner.invoke(app, args)
        self._assert_unconfirmed_logout(result, json_mode)
        assert mock_keyring.get(("geolens", f"{AFFECTED_INSTANCE}:api_key")) is None
        assert not _config.config_path().exists()

    @pytest.mark.parametrize("json_mode", [False, True])
    def test_invalid_utf8_credentials_file_cleans_keyring_then_reports_file_error(
        self, runner, tmp_xdg_home, mock_keyring, json_mode: bool
    ) -> None:
        _config.write_default_instance(AFFECTED_INSTANCE, "probe")
        mock_keyring[("geolens", AFFECTED_INSTANCE)] = "tok-affected"
        credentials = _config.credentials_path()
        credentials.parent.mkdir(parents=True, exist_ok=True)
        bad_bytes = b"\x81\x8d\x90not-utf8"
        credentials.write_bytes(bad_bytes)
        args = (["--json"] if json_mode else []) + ["logout"]
        result = runner.invoke(app, args)
        assert result.exit_code == 1, result.output
        output = _all_output(result)
        assert "Traceback" not in output
        assert "is corrupt" in output
        assert credentials.name in output
        if json_mode:
            assert "is corrupt" in _json_error(result)["error"]
        assert mock_keyring.get(("geolens", AFFECTED_INSTANCE)) is None
        assert credentials.read_bytes() == bad_bytes


UNPARSEABLE_MESSAGE = "Instance URL must be a valid http or https URL."
BAD_PORT_MESSAGE = "Instance URL port must be a number from 0 to 65535."
NO_HOST_MESSAGE = "Instance URL must include a host name."
INVALID_MESSAGES = {
    "https://[::1": UNPARSEABLE_MESSAGE,
    "https://geolens.example.org:notaport/api": BAD_PORT_MESSAGE,
    "HTTPS://[::1": UNPARSEABLE_MESSAGE,
    "HTTPS://geolens.example.org:notaport/api": BAD_PORT_MESSAGE,
    "https:///probeuser:probepass@geolens.example.org": NO_HOST_MESSAGE,
    "https:///probeuser:probepass@geolens.example.org/api": NO_HOST_MESSAGE,
    "HTTPS:///probeuser:probepass@geolens.example.org": NO_HOST_MESSAGE,
    "https:probeuser:probepass@geolens.example.org": NO_HOST_MESSAGE,
}
INVALID_URLS = list(INVALID_MESSAGES)


class TestUnparseableInstanceUrls:
    @pytest.fixture(autouse=True)
    def _no_client_or_network(self, monkeypatch) -> None:
        def fail(*_args, **_kwargs):
            raise AssertionError("an invalid instance URL must stop before the client")

        monkeypatch.setattr("geolens_cli.main.make_client", fail)
        monkeypatch.setattr("geolens_cli._sdk_helpers.make_client", fail)
        monkeypatch.setattr("geolens_cli.main._revoke_server_session", fail)

    @pytest.mark.parametrize("url", INVALID_URLS)
    def test_normalize_rejects_an_unparseable_url(self, url: str) -> None:
        with pytest.raises(_config.InvalidInstanceUrl) as excinfo:
            _config.normalize_instance_url(url)
        message = str(excinfo.value)
        assert message == INVALID_MESSAGES[url]
        assert url not in message

    @pytest.mark.parametrize("url", INVALID_URLS)
    def test_without_credentials_uses_a_fixed_label(self, url: str) -> None:
        assert _config.without_instance_credentials(url) == "the saved profile"

    @pytest.mark.parametrize("json_mode", [False, True])
    @pytest.mark.parametrize("url", INVALID_URLS)
    def test_login_refuses_an_unparseable_url(
        self, runner, tmp_xdg_home, mock_keyring, url: str, json_mode: bool
    ) -> None:
        args = (["--json"] if json_mode else []) + [
            "login",
            url,
            "--token",
            "tok-abc",
        ]
        result = runner.invoke(app, args)
        assert result.exit_code == 2, result.output
        output = _all_output(result)
        assert INVALID_MESSAGES[url] in output
        assert url not in output
        assert "Traceback" not in output
        assert mock_keyring == {}
        assert not _config.config_path().exists()
        if json_mode:
            assert INVALID_MESSAGES[url] in _json_error(result)["error"]

    @pytest.mark.parametrize("json_mode", [False, True])
    @pytest.mark.parametrize("url", INVALID_URLS)
    def test_override_is_refused(
        self, runner, tmp_xdg_home, mock_keyring, url: str, json_mode: bool
    ) -> None:
        _config.write_default_instance(CLEAN_INSTANCE, "probe")
        mock_keyring[("geolens", CLEAN_INSTANCE)] = "tok-clean"
        before = _config.config_path().read_bytes()
        args = (["--json"] if json_mode else []) + [
            "--instance",
            url,
            "whoami",
        ]
        result = runner.invoke(app, args)
        assert result.exit_code == 2, result.output
        output = _all_output(result)
        assert INVALID_MESSAGES[url] in output
        assert url not in output
        assert "Traceback" not in output
        assert _config.config_path().read_bytes() == before
        assert mock_keyring[("geolens", CLEAN_INSTANCE)] == "tok-clean"
        if json_mode:
            assert INVALID_MESSAGES[url] in _json_error(result)["error"]

    @pytest.mark.parametrize("json_mode", [False, True])
    @pytest.mark.parametrize("url", INVALID_URLS)
    def test_environment_override_is_refused(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, url: str, json_mode: bool
    ) -> None:
        _config.write_default_instance(CLEAN_INSTANCE, "probe")
        mock_keyring[("geolens", CLEAN_INSTANCE)] = "tok-clean"
        monkeypatch.setenv("GEOLENS_INSTANCE", url)
        args = (["--json"] if json_mode else []) + ["whoami"]
        result = runner.invoke(app, args)
        assert result.exit_code == 2, result.output
        output = _all_output(result)
        assert INVALID_MESSAGES[url] in output
        assert url not in output
        assert "Traceback" not in output
        assert _config.load_config().instance == CLEAN_INSTANCE
        assert mock_keyring[("geolens", CLEAN_INSTANCE)] == "tok-clean"
        if json_mode:
            assert INVALID_MESSAGES[url] in _json_error(result)["error"]

    @pytest.mark.parametrize("json_mode", [False, True])
    @pytest.mark.parametrize("url", INVALID_URLS)
    def test_saved_profile_is_refused(
        self, runner, tmp_xdg_home, mock_keyring, url: str, json_mode: bool
    ) -> None:
        _config.write_default_instance(url, "probe")
        mock_keyring[("geolens", url)] = "tok-affected"
        before = _config.config_path().read_bytes()
        args = (["--json"] if json_mode else []) + ["whoami"]
        result = runner.invoke(app, args)
        assert result.exit_code == 2, result.output
        output = _all_output(result)
        assert INVALID_MESSAGES[url] in output
        assert "geolens logout" in output
        assert url not in output
        assert "Traceback" not in output
        assert _config.config_path().read_bytes() == before
        assert mock_keyring[("geolens", url)] == "tok-affected"
        if json_mode:
            assert INVALID_MESSAGES[url] in _json_error(result)["error"]

    @pytest.mark.parametrize("json_mode", [False, True])
    @pytest.mark.parametrize("url", INVALID_URLS)
    def test_logout_clears_a_saved_unparseable_profile_locally(
        self, runner, tmp_xdg_home, mock_keyring, url: str, json_mode: bool
    ) -> None:
        _config.write_default_instance(url, "probe")
        mock_keyring[("geolens", url)] = "tok-affected"
        args = (["--json"] if json_mode else []) + ["logout"]
        result = runner.invoke(app, args)
        assert result.exit_code == 0, result.output
        output = _all_output(result)
        assert "the saved profile" in output
        assert url not in output
        assert "Traceback" not in output
        assert mock_keyring.get(("geolens", url)) is None
        assert not _config.config_path().exists()
        if json_mode:
            assert json.loads(result.stdout) == {
                "message": "Logged out of the saved profile",
                "ok": True,
                "session_revoked": False,
            }

    def test_logout_of_an_invalid_override_preserves_the_clean_default(
        self, runner, tmp_xdg_home, mock_keyring
    ) -> None:
        _config.write_default_instance(CLEAN_INSTANCE, "probe")
        mock_keyring[("geolens", CLEAN_INSTANCE)] = "tok-clean"
        result = runner.invoke(app, ["--instance", INVALID_URLS[0], "logout"])
        assert result.exit_code == 0, result.output
        output = _all_output(result)
        assert "the saved profile" in output
        assert INVALID_URLS[0] not in output
        assert "Traceback" not in output
        assert _config.config_path().is_file()
        assert _config.load_config().instance == CLEAN_INSTANCE
        assert mock_keyring[("geolens", CLEAN_INSTANCE)] == "tok-clean"

    @pytest.mark.parametrize("json_mode", [False, True])
    def test_logout_unsuffixed_invalid_override_clears_saved_api_profile_locally(
        self, runner, tmp_xdg_home, mock_keyring, json_mode: bool
    ) -> None:
        saved = "https://geolens.example.org:notaport/api"
        override = "https://geolens.example.org:notaport"
        _config.write_default_instance(saved, "probe")
        mock_keyring[("geolens", saved)] = "tok-affected"
        args = (["--json"] if json_mode else []) + [
            "--instance",
            override,
            "logout",
        ]
        result = runner.invoke(app, args)
        assert result.exit_code == 0, result.output
        output = _all_output(result)
        assert "the saved profile" in output
        assert "notaport" not in output
        assert "Traceback" not in output
        assert mock_keyring.get(("geolens", saved)) is None
        assert not _config.config_path().exists()
        if json_mode:
            assert json.loads(result.stdout) == {
                "message": "Logged out of the saved profile",
                "ok": True,
                "session_revoked": False,
            }

    def test_logout_unsuffixed_invalid_override_preserves_an_unrelated_default(
        self, runner, tmp_xdg_home, mock_keyring
    ) -> None:
        saved = "https://geolens.example.org:notaport/api"
        override = "https://geolens.example.org:notaport"
        _config.write_default_instance(CLEAN_INSTANCE, "probe")
        mock_keyring[("geolens", CLEAN_INSTANCE)] = "tok-clean"
        mock_keyring[("geolens", saved)] = "tok-affected"
        result = runner.invoke(app, ["--instance", override, "logout"])
        assert result.exit_code == 0, result.output
        output = _all_output(result)
        assert "the saved profile" in output
        assert "notaport" not in output
        assert "Traceback" not in output
        assert mock_keyring.get(("geolens", saved)) is None
        assert mock_keyring[("geolens", CLEAN_INSTANCE)] == "tok-clean"
        assert _config.config_path().is_file()
        assert _config.load_config().instance == CLEAN_INSTANCE

    @pytest.mark.parametrize("json_mode", [False, True])
    @pytest.mark.parametrize("url", INVALID_URLS)
    def test_logout_of_a_saved_api_key_profile_reports_revoked(
        self, runner, tmp_xdg_home, mock_keyring, url: str, json_mode: bool
    ) -> None:
        _config.write_default_instance(url, "probe")
        mock_keyring[("geolens", f"{url}:api_key")] = "key-affected"
        args = ["logout"]
        if json_mode:
            args.insert(0, "--json")
        result = runner.invoke(app, args)
        assert result.exit_code == 0, result.output
        output = _all_output(result)
        assert "the saved profile" in output
        assert "Sign out from the web app" not in output
        assert mock_keyring.get(("geolens", f"{url}:api_key")) is None
        assert not _config.config_path().exists()
        if json_mode:
            payload = json.loads(result.stdout)
            assert payload == {
                "message": "Logged out of the saved profile",
                "ok": True,
                "session_revoked": True,
            }
