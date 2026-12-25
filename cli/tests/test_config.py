"""Config module — XDG paths, TOML round-trip, atomic write, mode 0600."""
from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import tomllib

from geolens_cli.config import (
    atomic_write_text,
    config_path,
    credentials_path,
    get_instance_from_env,
    get_token_from_env,
    load_config,
    normalize_instance_url,
    write_default_instance,
)
from geolens_cli.refresh import load_refresh_auth


def _run_in_c_locale(script: str, *args: str) -> str:
    # In UTF-8 mode, or with the C locale coerced, any read would be UTF-8.
    result = subprocess.run(
        [sys.executable, "-X", "utf8=0", "-c", script, *args],
        env={**os.environ, "LC_ALL": "C", "PYTHONCOERCECLOCALE": "0"},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


class TestXdgPaths:
    def test_config_path_under_xdg_home(self, tmp_xdg_home) -> None:
        assert config_path() == tmp_xdg_home / "geolens" / "config.toml"

    def test_credentials_path_under_xdg_home(self, tmp_xdg_home) -> None:
        assert credentials_path() == tmp_xdg_home / "geolens" / "credentials.toml"


class TestConfigRoundTrip:
    def test_load_when_missing_returns_empty(self, tmp_xdg_home) -> None:
        cfg = load_config()
        assert cfg.instance is None
        assert cfg.username is None

    def test_write_then_load_roundtrip(self, tmp_xdg_home) -> None:
        write_default_instance("https://x.example.com", username="alice")
        cfg = load_config()
        assert cfg.instance == "https://x.example.com"
        assert cfg.username == "alice"

    def test_load_reads_utf8_whatever_the_locale(self, tmp_xdg_home) -> None:
        write_default_instance("https://geolens.example.org/api", "Zo\u00eb")
        script = (
            "from geolens_cli.config import AppConfig;"
            "print(ascii(AppConfig.load().username))"
        )
        assert _run_in_c_locale(script) == ascii("Zo\u00eb")

    def test_an_auth_file_reads_as_utf8_whatever_the_locale(self, tmp_path) -> None:
        path = tmp_path / "auth.json"
        path.write_text(
            '{"method": "basic", "username": "Zo\u00eb", "password": "example"}',
            encoding="utf-8",
        )
        script = (
            "import sys; from pathlib import Path;"
            "from geolens_cli.refresh import load_refresh_auth;"
            "print(ascii(load_refresh_auth(Path(sys.argv[1])).to_dict()['username']))"
        )
        assert _run_in_c_locale(script, str(path)) == ascii("Zo\u00eb")

    def test_load_accepts_a_byte_order_mark(self, tmp_xdg_home) -> None:
        write_default_instance("https://geolens.example.org/api", "alice")
        config_path().write_bytes(b"\xef\xbb\xbf" + config_path().read_bytes())
        assert load_config().username == "alice"

    def test_an_auth_file_with_a_byte_order_mark_loads(self, tmp_path) -> None:
        path = tmp_path / "auth.json"
        path.write_text(
            '{"method": "basic", "username": "alice", "password": "example"}',
            encoding="utf-8-sig",
        )
        assert load_refresh_auth(path).to_dict()["username"] == "alice"

    def test_an_auth_file_in_another_encoding_is_reported_as_unreadable(
        self, tmp_path
    ) -> None:
        path = tmp_path / "auth.json"
        path.write_bytes(b'{"method": "basic", "username": "Zo\xeb"}')
        with pytest.raises(ValueError, match="^Could not read structured credential"):
            load_refresh_auth(path)

    def test_write_omits_username_when_none(self, tmp_xdg_home) -> None:
        write_default_instance("https://x.example.com", username=None)
        data = tomllib.loads(config_path().read_text())
        assert data["default"]["instance"] == "https://x.example.com"
        assert "username" not in data["default"]

    def test_config_toml_never_contains_token(self, tmp_xdg_home) -> None:
        """Tokens never appear in config.toml."""
        write_default_instance("https://x.example.com", username="alice")
        text = config_path().read_text()
        assert "token" not in text.lower()
        assert "api_key" not in text.lower()


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes only")
class TestFileModes:
    def test_credentials_file_mode_0600(self, tmp_xdg_home) -> None:
        atomic_write_text(credentials_path(), "x = 1\n", mode=0o600)
        actual_mode = stat.S_IMODE(credentials_path().stat().st_mode)
        assert actual_mode == 0o600, f"got {oct(actual_mode)}"

    def test_parent_dir_mode_0700(self, tmp_xdg_home) -> None:
        atomic_write_text(credentials_path(), "x = 1\n", mode=0o600, tighten_parent=True)
        actual_mode = stat.S_IMODE(credentials_path().parent.stat().st_mode)
        assert actual_mode == 0o700, f"got {oct(actual_mode)}"

    def test_non_secret_write_does_not_tighten_parent(self, tmp_path: Path) -> None:
        """atomic_write_text for non-secret outputs must NOT chmod the parent."""
        # Pre-set the parent to a wide-open mode so we can detect any narrowing.
        tmp_path.chmod(0o755)
        target = tmp_path / "output.json"
        atomic_write_text(target, '{"a": 1}\n', mode=0o644)
        actual_parent_mode = stat.S_IMODE(tmp_path.stat().st_mode)
        assert actual_parent_mode == 0o755, (
            f"BUG-014: atomic_write_text chmoded parent to {oct(actual_parent_mode)}; "
            "non-secret exports must leave the parent dir mode unchanged"
        )

    def test_secret_write_tightens_parent(self, tmp_xdg_home) -> None:
        """Secret files (credentials) still tighten the parent dir to 0700."""
        atomic_write_text(credentials_path(), "x = 1\n", mode=0o600, tighten_parent=True)
        actual_parent_mode = stat.S_IMODE(credentials_path().parent.stat().st_mode)
        assert actual_parent_mode == 0o700, f"got {oct(actual_parent_mode)}"


class TestEnvOverrides:
    def test_get_instance_from_env(self, monkeypatch) -> None:
        monkeypatch.setenv("GEOLENS_INSTANCE", "https://from-env.example.com")
        assert get_instance_from_env() == "https://from-env.example.com"

    def test_get_token_from_env(self, monkeypatch) -> None:
        monkeypatch.setenv("GEOLENS_TOKEN", "abc.def.ghi")
        assert get_token_from_env() == "abc.def.ghi"

    def test_env_unset_returns_none(self, monkeypatch) -> None:
        monkeypatch.delenv("GEOLENS_INSTANCE", raising=False)
        monkeypatch.delenv("GEOLENS_TOKEN", raising=False)
        assert get_instance_from_env() is None
        assert get_token_from_env() is None


class TestNormalizeInstanceUrl:
    def test_strips_trailing_slash(self) -> None:
        # Trailing slash stripped; /api auto-appended.
        assert (
            normalize_instance_url("https://x.example.com/")
            == "https://x.example.com/api"
        )

    def test_strips_whitespace(self) -> None:
        assert (
            normalize_instance_url("  https://x.example.com  ")
            == "https://x.example.com/api"
        )

    def test_rejects_empty(self) -> None:
        with pytest.raises(ValueError, match="must not be empty"):
            normalize_instance_url("")

    def test_rejects_non_http_scheme(self) -> None:
        with pytest.raises(ValueError, match="http or https"):
            normalize_instance_url("ftp://x.example.com")


class TestNormalizeInstanceUrlApiPrefix:
    """Bare origin auto-gains /api; existing /api configs are stable."""

    def test_bare_origin_appends_api(self) -> None:
        assert (
            normalize_instance_url("https://x.example.com")
            == "https://x.example.com/api"
        )

    def test_existing_api_suffix_not_doubled(self) -> None:
        assert (
            normalize_instance_url("https://x.example.com/api")
            == "https://x.example.com/api"
        )

    def test_existing_api_suffix_with_trailing_slash_idempotent(self) -> None:
        assert (
            normalize_instance_url("https://x.example.com/api/")
            == "https://x.example.com/api"
        )

    def test_api_mid_path_not_doubled(self) -> None:
        # Sub-path deployments (reverse proxy under /geolens/api) keep /api.
        assert (
            normalize_instance_url("https://x.example.com/geolens/api")
            == "https://x.example.com/geolens/api"
        )

    def test_trailing_slash_and_bare_origin_resolve_to_same_key(self) -> None:
        # Slash variant and bare origin canonicalize identically.
        assert normalize_instance_url(
            "https://x.example.com/"
        ) == normalize_instance_url("https://x.example.com")


class TestLoginStoresApiCanonicalInstance:
    """`geolens login <bare-origin>` stores the /api-suffixed URL."""

    def test_login_bare_origin_stores_api_suffix(
        self, runner, tmp_xdg_home, mock_keyring
    ) -> None:
        from geolens_cli.main import app

        result = runner.invoke(
            app, ["login", "https://x.example.com", "--token", "tok-abc"]
        )
        assert result.exit_code == 0, result.output
        cfg = load_config()
        assert cfg.instance == "https://x.example.com/api"
        # Credential keyed under the canonical /api form.
        assert mock_keyring.get(("geolens", "https://x.example.com/api")) == "tok-abc"

    def test_login_existing_api_suffix_not_doubled(
        self, runner, tmp_xdg_home, mock_keyring
    ) -> None:
        from geolens_cli.main import app

        result = runner.invoke(
            app, ["login", "https://x.example.com/api", "--token", "tok-abc"]
        )
        assert result.exit_code == 0, result.output
        cfg = load_config()
        assert cfg.instance == "https://x.example.com/api"
