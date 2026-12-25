# SPDX-License-Identifier: Apache-2.0
"""XDG-compliant config + atomic TOML I/O for the GeoLens CLI.

Hand-maintained — NOT regenerated. config.toml stores the active instance
URL and username; credentials.toml stores tokens (only when --no-keyring
is set or the keyring is unavailable). Tokens never appear in config.toml.
"""
from __future__ import annotations

import os
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import tomli_w
from platformdirs import user_config_dir

APP_NAME = "geolens"


def _config_dir() -> Path:
    # platformdirs honors XDG_CONFIG_HOME on Linux, AppData on Windows.
    # appauthor=False so the path is ~/.config/geolens (not ~/.config/geolens/geolens).
    return Path(user_config_dir(APP_NAME, appauthor=False))


def config_path() -> Path:
    return _config_dir() / "config.toml"


def credentials_path() -> Path:
    return _config_dir() / "credentials.toml"


class ConfigFileCorrupt(Exception):
    """Raised by ``AppConfig.load()`` when config.toml exists but cannot
    be read or parsed.

    Returning an empty config instead made a corrupt file
    indistinguishable from a fresh install, so every command reported
    "No instance configured" and pointed at login, which would then
    overwrite the file without ever naming the real problem.
    """

    def __init__(self, path: Path, detail: str, *, unreadable: bool = False) -> None:
        super().__init__(f"config file at {path} is corrupt: {detail}")
        self.path = path
        self.detail = detail
        self.unreadable = unreadable

    @property
    def problem(self) -> str:
        """What is wrong with the file, for the message shown to the user."""
        if self.unreadable:
            return f"{self.path} could not be read ({self.detail})"
        return f"{self.path} is corrupt ({self.detail})"


@dataclass
class AppConfig:
    instance: Optional[str] = None
    username: Optional[str] = None

    @classmethod
    def load(cls) -> "AppConfig":
        path = config_path()
        if not path.is_file():
            return cls()
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8-sig"))
        except OSError as exc:
            raise ConfigFileCorrupt(
                path, exc.strerror or type(exc).__name__, unreadable=True
            ) from exc
        except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
            raise ConfigFileCorrupt(path, str(exc)) from exc
        default = data.get("default", {})
        if not isinstance(default, dict):
            raise ConfigFileCorrupt(path, "[default] is not a table")
        instance = default.get("instance")
        username = default.get("username")
        if not all(
            value is None or isinstance(value, str)
            for value in (instance, username)
        ):
            raise ConfigFileCorrupt(
                path, "instance and username must be strings"
            )
        return cls(instance=instance, username=username)


def load_config() -> AppConfig:
    return AppConfig.load()


def write_default_instance(instance: str, username: Optional[str]) -> None:
    """Write the active instance URL + username to config.toml.

    Does NOT write tokens. Tokens go to keyring or credentials.toml.
    """
    section: dict[str, str] = {"instance": instance}
    if username is not None:
        section["username"] = username
    payload = {"default": section}
    atomic_write_text(config_path(), tomli_w.dumps(payload), mode=0o600, tighten_parent=True)


def atomic_write_text(
    path: Path,
    content: str,
    *,
    mode: int = 0o600,
    tighten_parent: bool = False,
) -> None:
    """Write content to path atomically with the given file mode.

    Writes a tempfile in the same dir, chmods it, then os.replace()s it.

    Args:
        path: Destination file path.
        content: Text content to write.
        mode: File permission mode (default 0o600 for secrets).
        tighten_parent: When True, create/chmod the parent directory to 0o700.
            Use this only for SECRET files (e.g. credentials.toml). For
            non-secret outputs (e.g. ``geolens export stac -o file``), leave
            this False so the parent directory's mode is not changed.
    """
    if tighten_parent:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            # On some platforms (Windows) chmod is a no-op; not fatal.
            pass
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        os.write(fd, content.encode("utf-8"))
        os.close(fd)
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def get_instance_from_env() -> Optional[str]:
    return os.environ.get("GEOLENS_INSTANCE")


def get_token_from_env() -> Optional[str]:
    return os.environ.get("GEOLENS_TOKEN")


class InstanceUrlWithCredentials(ValueError):
    """An instance URL embeds a username or password.

    httpx sends URL userinfo as Basic auth, overriding the stored credential,
    and commands that print the instance would show the password.
    """

    message = (
        "Instance URL must be a valid http or https URL without a username or "
        "password, for example https://geolens.example.com."
    )

    def __init__(self) -> None:
        super().__init__(self.message)


class InvalidInstanceUrl(ValueError):
    """An instance URL cannot be parsed, names no host, or has an unusable port.

    The message must not repeat the URL, which can hold a password.
    """


def instance_url_has_credentials(url: str) -> bool:
    """Return True when ``url`` embeds a username or password.

    An empty ``@`` or ``:@`` holds neither, and httpx sends no Basic auth for it.
    """
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return bool(parts.username or parts.password)


def without_instance_credentials(url: str) -> str:
    """Return ``url`` without any userinfo, for display in messages.

    A URL without a host gets a fixed label: in ``user:password@host`` the
    password is not parsed as userinfo, so it could not be removed.
    """
    from urllib.parse import urlsplit, urlunsplit

    try:
        parts = urlsplit(url)
        _ = parts.port
    except ValueError:
        return "the saved profile"
    if not parts.hostname:
        return "the saved profile"
    netloc = parts.netloc.rsplit("@", 1)[-1]
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def legacy_logout_instance_url(url: str) -> str:
    """Return the credential key older versions stored for an instance URL.

    Older versions appended ``/api`` without validating the port, so a local
    logout override without that suffix must still find the profile saved
    under the normalized path.
    """
    url = url.strip().rstrip("/")
    try:
        if _has_api_prefix(url):
            return url
    except ValueError:
        return url
    return f"{url}/api"


def normalize_instance_url(url: str, *, allow_credentials: bool = False) -> str:
    """Canonicalize an instance URL to the single form used for storage AND lookup.

    Performs, in order:
      * strip surrounding whitespace;
      * reject a URL that cannot be parsed, or whose port is unusable;
      * reject embedded usernames or passwords unless ``allow_credentials``
        (only local logout needs that key to remove an affected profile);
      * reject an http(s) URL with no host, as in
        ``https:///user:password@host``, whose path can hold a password. This
        check and the one above run before the scheme check because
        ``active_instance()`` passes a URL that fails that one through
        unchanged, and ``HTTPS://`` fails it;
      * reject anything not starting ``http://`` or ``https://`` via ValueError;
      * strip trailing slashes;
      * auto-append the required ``/api`` path prefix when missing,
        idempotently — a URL that already ends in ``/api`` (or has ``/api/``
        somewhere mid-path) is left untouched so existing ``/api``-suffixed
        configs keep resolving.

    Both ``geolens login`` (store side) and ``active_instance()`` (lookup side)
    route through this one function so a trailing-slash or missing-``/api``
    variant resolves to the same canonical key.
    """
    url = url.strip()
    if not url:
        raise ValueError("Instance URL must not be empty")

    from urllib.parse import urlsplit

    try:
        parts = urlsplit(url)
    except ValueError:
        raise InvalidInstanceUrl(
            "Instance URL must be a valid http or https URL."
        ) from None
    try:
        _ = parts.port
    except ValueError:
        raise InvalidInstanceUrl(
            "Instance URL port must be a number from 0 to 65535."
        ) from None
    if not allow_credentials and instance_url_has_credentials(url):
        raise InstanceUrlWithCredentials()
    if parts.scheme in ("http", "https") and not parts.hostname:
        raise InvalidInstanceUrl("Instance URL must include a host name.")
    if not url.startswith(("http://", "https://")):
        raise ValueError("Instance URL must be a valid http or https URL.")
    url = url.rstrip("/")
    if not _has_api_prefix(url):
        url = f"{url}/api"
    return url


def _has_api_prefix(url: str) -> bool:
    """Return True if ``url`` already carries the ``/api`` path prefix.

    Idempotency guard: matches a trailing ``/api`` segment or an
    ``/api/`` segment anywhere in the path so we never double-append.
    """
    from urllib.parse import urlsplit

    path = urlsplit(url).path.rstrip("/")
    if not path:
        return False
    segments = path.split("/")
    return "api" in segments
