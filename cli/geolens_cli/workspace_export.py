# SPDX-License-Identifier: Apache-2.0
"""`geolens workspace export`: write a workspace package from the server.

Hand-maintained. The command asks the server for an export, waits for the
worker to write it, downloads every file by its position into
``OUTPUT.partial``, and checks each file's size and SHA-256 against
``workspace.json``. Only then is the directory renamed to OUTPUT, or packed
into one stored ZIP with ``--zip``. The server's copy is deleted only after
flushing the published package to disk.

The routes are called by path through the SDK's httpx client. A 401 is retried
once through ``call_sdk_with_reauth``. A 429 waits for ``Retry-After`` or
reports when to retry if the delay reaches the automatic wait limit. An
interrupted file resumes with ``Range``, and a file already on disk whose
checksum matches is kept, so running the command again is cheap. Ctrl-C leaves
the server's job running; the export's id is kept in the ``.partial``
directory, and the same command follows it.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import stat
import sys
import tempfile
import threading
import time
import unicodedata
import uuid
import zipfile
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import FrameType, SimpleNamespace
from typing import Annotated, Any, BinaryIO, Optional

import typer
from rich.markup import escape

from ._sdk_helpers import (
    EXIT_AUTH,
    EXIT_BLOCKED,
    EXIT_GENERIC,
    EXIT_NETWORK,
    EXIT_OK,
    EXIT_SERVER,
    EXIT_USAGE,
    EXTENDED_REQUEST_TIMEOUT_SECONDS,
    call_sdk_with_reauth,
    network_error_text,
    reset_error_output,
    set_error_output,
)
from .arcgis_migrate_state import _lock_exclusive
from .arcgis_portal import MAX_RETRY_AFTER, _retry_after
from .arcgis_report import write_private

app = typer.Typer(no_args_is_help=True, help="Workspace export commands")

EXPORTS = "/admin/workspace/exports"
PARTIAL_SUFFIX = ".partial"
STATE_FILE = ".geolens-export.json"
MANIFEST = "workspace.json"
RATE_LIMIT_ATTEMPTS = 5
RATE_LIMIT_WAIT = 5.0
POLL_INTERVAL_SECONDS = 2.0
# How long an export may wait for a worker before the command stops waiting.
QUEUE_WAIT_SECONDS = 600.0
EXIT_INTERRUPTED = 130
_CHUNK = 1024 * 1024
_ZIP_DATE = (1980, 1, 1, 0, 0, 0)
# 403 codes that mean "not permitted"; any other coded 403 is the server's
# approval rule refusing.
_NOT_PERMITTED = frozenset(
    {"api_key_scope", "password_change_required", "workspace_export_not_yours"}
)

_UUID = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
# Every path a package may hold, as the server's package grammar has it.
_PACKAGE_PATH = re.compile(
    r"report\.json"
    r"|objects/(?:users|groups|collections|relationships|icons)\.json"
    rf"|objects/(?:datasets|maps|stories)/{_UUID}\.json"
    rf"|data/{_UUID}\.parquet"
    r"|files/[0-9a-f]{64}"
)


class Stop(Exception):
    """End the command with ``code`` after printing ``message``."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


class MayHaveStarted(Stop):
    """An export may be running, but no readable reply says so."""


class Gone(Stop):
    """The server no longer has all the files for this export."""


def clean(text: Any) -> str:
    """``text`` without control or format characters, for a terminal."""
    value = "" if text is None else str(text)
    return "".join(ch for ch in value if unicodedata.category(ch)[0] != "C")


def _detail(response: Any) -> dict[str, Any]:
    try:
        body = json.loads(response.content or b"null")
    except ValueError:
        return {}
    detail = body.get("detail") if isinstance(body, dict) else None
    return detail if isinstance(detail, dict) else {"message": detail}


def _message(response: Any) -> str:
    detail = _detail(response)
    text = clean(detail.get("message") or "no detail")
    code = detail.get("code")
    return f"{text} ({clean(code)})" if code else text


def _retry_guidance(response: Any) -> str:
    wait = clean(response.headers.get("retry-after", "")).strip()
    if wait.isdigit():
        return f" Try again in {wait} seconds."
    return f" Try again after {wait}." if wait else ""


def _unreadable(advice: str, code: int = EXIT_SERVER) -> Stop:
    return Stop(code, f"The server's reply could not be read. {advice}")


def _object(response: Any) -> dict[str, Any] | None:
    """The reply's JSON object, or None when it isn't one."""
    try:
        body = response.json()
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def _follow(export_id: str) -> str:
    return f"Run the same command again to follow export {export_id}."


def _refused(response: Any) -> Stop:
    """The exit for a transfer the server's approval rule refused."""
    return Stop(
        EXIT_BLOCKED,
        f"The server's approval rule refused: {_message(response)}.{_retry_guidance(response)}",
    )


class Server:
    """The export routes of the active instance."""

    def __init__(self, sdk: Any, instance: str | None, sleep: Callable[[float], None]):
        self.client = sdk.client
        self.instance = instance
        self.kind = sdk.credential_kind
        self.provenance = sdk.credential_provenance
        self.sleep = sleep

    def _replaced(self, new: Any) -> None:
        self.client = new

    def _once(
        self,
        method: str,
        path: str,
        stream: bool,
        kwargs: dict[str, Any],
        before_send: Callable[[], None] | None,
        advice: str | None,
    ) -> Any:
        import httpx  # lazy, only for exception types

        def send(client: Any) -> Any:
            http = client.get_httpx_client()
            # Rate limits and reauthentication can delay a delete.
            if before_send is not None:
                before_send()
            try:
                response = http.send(
                    http.build_request(method, path, **kwargs), stream=stream
                )
            except httpx.RequestError as exc:
                # Cleanup is advisory. Keep the SDK from reporting a failed command.
                if method == "DELETE":
                    raise Stop(EXIT_NETWORK, type(exc).__name__) from None
                if advice is None or isinstance(
                    exc, (httpx.ConnectError, httpx.ConnectTimeout)
                ):
                    raise
                if isinstance(exc, httpx.DecodingError):
                    raise _unreadable(advice) from None
                reason = (
                    "Request timed out"
                    if isinstance(exc, httpx.TimeoutException)
                    else network_error_text(exc)
                )
                raise Stop(EXIT_NETWORK, f"{reason}. {advice}") from None
            if stream and response.status_code not in (200, 206):
                # Errors are small; read them so the caller can show the detail.
                response.read()
                response.close()
            return response

        return call_sdk_with_reauth(
            send,
            instance=self.instance,
            credential_kind=self.kind,
            credential_provenance=self.provenance,
            on_reauthenticated=self._replaced,
            client=self.client,
        )

    def request(
        self,
        method: str,
        path: str,
        *,
        stream: bool = False,
        before_send: Callable[[], None] | None = None,
        advice: str | None = None,
        **kwargs: Any,
    ) -> Any:
        """Retry short rate limits and report longer waits to the caller.

        ``advice`` is for a request about work the server may hold: what to do
        when its reply is lost or can't be read.
        """
        for attempt in range(1, RATE_LIMIT_ATTEMPTS + 1):
            response = self._once(method, path, stream, kwargs, before_send, advice)
            if response.status_code != 429:
                break
            wait = _retry_after(response.headers)
            # The shared parser caps both HTTP dates and numeric delays.
            if wait == MAX_RETRY_AFTER:
                raise Stop(EXIT_GENERIC, f"Rate limited.{_retry_guidance(response)}")
            if attempt == RATE_LIMIT_ATTEMPTS:
                break
            self.sleep(RATE_LIMIT_WAIT if wait is None else wait)
        status = response.status_code
        if status == 401:
            raise Stop(EXIT_AUTH, f"Not signed in: {_message(response)}")
        if status == 403:
            code = _detail(response).get("code")
            if isinstance(code, str) and code not in _NOT_PERMITTED:
                raise _refused(response)
            raise Stop(EXIT_AUTH, f"Not permitted: {_message(response)}")
        if status >= 500:
            raise Stop(EXIT_SERVER, f"Server error ({status}): {_message(response)}")
        return response


# Where the package goes


def _open_flags() -> int:
    return getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)


def _metadata(path: Path, *, directory: bool = False) -> os.stat_result | None:
    """Only a real directory or a regular file with no other links."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        or (directory and not stat.S_ISDIR(info.st_mode))
        or (not directory and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1))
    ):
        raise Stop(EXIT_USAGE, f"{path}: unsafe file or directory")
    return info


def _private_dir(path: Path) -> None:
    if _metadata(path, directory=True) is None:
        path.mkdir(mode=0o700)
    elif os.name != "nt":
        os.chmod(path, 0o700)


def _require_unused(output: Path) -> None:
    if os.path.lexists(output):
        raise Stop(EXIT_USAGE, f"{output}: exists already; choose a new path")


@contextmanager
def _locked(output: Path) -> Iterator[None]:
    """Keep the lock file in place so every contender locks the same inode."""
    _require_unused(output)
    if not output.parent.is_dir():
        raise Stop(EXIT_USAGE, f"{output.parent}: isn't a directory")
    lock = output.with_name(f".{output.name}.lock")
    _metadata(lock)
    fd = os.open(lock, os.O_CREAT | os.O_RDWR | _open_flags(), 0o600)
    with os.fdopen(fd, "r+b") as handle:
        try:
            _lock_exclusive(handle)
        except OSError:
            raise Stop(EXIT_USAGE, f"{output}: another export holds the lock") from None
        _require_unused(output)
        yield


def _check_path(path: str) -> None:
    if not _PACKAGE_PATH.fullmatch(path):
        raise Stop(
            EXIT_GENERIC, f"The package lists a path it may not hold: {clean(path)!r}"
        )


def inside(root: Path, path: str) -> Path:
    """Where the package file ``path`` goes under ``root``, its folders made.

    Refuses any path the package grammar doesn't allow, and a folder or file
    there that is a link, so nothing is written outside ``root``.
    """
    if path != MANIFEST:
        _check_path(path)
    _metadata(root, directory=True)
    target = root
    for part in path.split("/")[:-1]:
        target = target / part
        _private_dir(target)
    target = target / path.rsplit("/", 1)[-1]
    _metadata(target)
    if os.path.commonpath([root.resolve(), target.resolve()]) != str(root.resolve()):
        raise Stop(EXIT_GENERIC, f"{clean(path)!r} would leave the output directory")
    return target


@dataclass(frozen=True)
class Entry:
    position: int
    path: str
    size: int
    sha256: str


def _entries(manifest: bytes, count: int | None = None) -> list[Entry]:
    """The files ``workspace.json`` lists, checked as far as the CLI needs."""
    try:
        files = json.loads(manifest)["files"]
        entries = [
            Entry(n, str(f["path"]), int(f["size"]), str(f["sha256"]))
            for n, f in enumerate(files)
        ]
    except (ValueError, KeyError, TypeError):
        raise Stop(EXIT_GENERIC, "The server's workspace.json can't be read.") from None
    if count is not None and len(entries) + 1 != count:
        raise Stop(EXIT_GENERIC, "workspace.json and the server list different files.")
    seen: set[str] = set()
    for entry in entries:
        _check_path(entry.path)
        if (
            entry.path in seen
            or entry.size < 0
            or not re.fullmatch("[0-9a-f]{64}", entry.sha256)
        ):
            raise Stop(
                EXIT_GENERIC, f"workspace.json lists {clean(entry.path)!r} badly."
            )
        seen.add(entry.path)
    return entries


# Downloading


def _hash_prefix(
    path: Path, digest: Any, copy: BinaryIO | None = None, *, sync: bool = False
) -> tuple[int, os.stat_result]:
    size = 0
    _metadata(path)
    # Windows requires a writable handle to flush a resumed file.
    access = os.O_RDWR if sync and os.name == "nt" else os.O_RDONLY
    fd = os.open(path, access | _open_flags())
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(fd)
        if sync:
            os.fsync(fd)
        while chunk := handle.read(_CHUNK):
            digest.update(chunk)
            size += len(chunk)
            if copy is not None:
                copy.write(chunk)
    return size, info


@contextmanager
def _destination(
    root: Path,
    path: str,
    original: _FileVersion | None,
    *,
    append: bool,
) -> Iterator[BinaryIO]:
    target = inside(root, path)
    flags = os.O_WRONLY | _open_flags()
    if append:
        flags |= os.O_APPEND
    if original is None:
        flags |= os.O_CREAT | os.O_EXCL
    fd = os.open(target, flags, 0o600)
    with os.fdopen(fd, "wb") as handle:
        # The target might have changed while waiting for the server. Never
        # truncate before matching the open descriptor to the checked file.
        info = os.fstat(fd)
        if original is not None and (
            info.st_nlink != 1 or original != _file_version(info)
        ):
            raise Stop(EXIT_USAGE, f"{target}: file changed during download")
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        if not append:
            handle.truncate(0)
        yield handle
        # A later read can succeed from cache despite a delayed write error.
        handle.flush()
        os.fsync(fd)


def fetch(
    server: Server,
    export_id: str,
    entry: Entry,
    partial: _Partial,
    original: _FileVersion | None,
) -> bool:
    """Download and check a package member's size and SHA-256.

    Keep a matching local copy and resume a shorter one. Return whether
    anything was downloaded.
    """
    import httpx  # lazy, only for exception types

    partial.check()
    root = partial.root
    target = inside(root, entry.path)
    digest = hashlib.sha256()
    have = 0
    _require_version(target, original)
    if original is not None:
        have, _ = _hash_prefix(target, digest, sync=True)
        if have == entry.size and digest.hexdigest() == entry.sha256:
            return False
        if have >= entry.size:
            have, digest = 0, hashlib.sha256()
    etag = f'"{entry.sha256}"'
    headers = {"Range": f"bytes={have}-", "If-Range": etag} if have else {}
    response = server.request(
        "GET",
        f"{EXPORTS}/{export_id}/files/{entry.position}",
        stream=True,
        headers=headers,
    )
    try:
        status = response.status_code
        if status == 410:
            raise Gone(
                EXIT_GENERIC,
                f"{entry.path} is no longer on the server: {_message(response)}",
            )
        if status not in (200, 206):
            raise Stop(
                EXIT_GENERIC, f"Couldn't download {entry.path}: {_message(response)}"
            )
        if response.headers.get("etag") != etag:
            raise Stop(
                EXIT_GENERIC,
                f"The server's {entry.path} isn't the one workspace.json lists.",
            )
        if status == 206:
            if not response.headers.get("content-range", "").startswith(
                f"bytes {have}-"
            ):
                raise Stop(
                    EXIT_GENERIC, f"The server sent the wrong part of {entry.path}."
                )
        else:
            have, digest = 0, hashlib.sha256()
        partial.check()
        with _destination(root, entry.path, original, append=status == 206) as handle:
            try:
                for chunk in response.iter_bytes():
                    have += len(chunk)
                    if have > entry.size:
                        break
                    digest.update(chunk)
                    handle.write(chunk)
            except (httpx.TransportError, httpx.DecodingError) as exc:
                # What arrived stays on disk, so the next run resumes it.
                raise Stop(
                    EXIT_NETWORK,
                    f"{network_error_text(exc)}. Run the same command "
                    f"again to resume export {export_id}.",
                ) from None
    finally:
        response.close()
    if have != entry.size or digest.hexdigest() != entry.sha256:
        raise Stop(
            EXIT_GENERIC,
            f"{entry.path} doesn't match workspace.json. Run the command again to "
            "download it again.",
        )
    return True


def _manifest(server: Server, export_id: str, state: dict[str, Any]) -> bytes:
    position = state.get("manifest_position")
    package_id = state.get("package_id")
    if not isinstance(position, int) or not isinstance(package_id, str):
        raise Stop(EXIT_GENERIC, f"Export {export_id} lists no files.")
    response = server.request("GET", f"{EXPORTS}/{export_id}/files/{position}")
    if response.status_code == 410:
        raise Gone(
            EXIT_GENERIC, f"Couldn't download workspace.json: {_message(response)}"
        )
    if response.status_code != 200:
        raise Stop(
            EXIT_GENERIC, f"Couldn't download workspace.json: {_message(response)}"
        )
    data = response.content
    if hashlib.sha256(data).hexdigest() != package_id:
        raise Stop(
            EXIT_GENERIC, "workspace.json doesn't match the export's package id."
        )
    return data


# The export's progress


@dataclass(frozen=True)
class Request:
    selection: list[str] | None
    include_originals: bool

    def body(self, **extra: Any) -> dict[str, Any]:
        return {
            "selection": self.selection,
            "include_originals": self.include_originals,
            **extra,
        }

    def fingerprint(self) -> str:
        """Keep the marker read for each member independent of selection size."""
        data = json.dumps(self.body(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(data.encode("utf-8")).hexdigest()

    def matches(self, marker: dict[str, Any]) -> bool:
        if "request" in marker:
            return "request_sha256" not in marker and marker["request"] == self.body()
        return marker.get("request_sha256") == self.fingerprint()


def _directories(paths: Iterable[str]) -> set[str]:
    folders = set()
    for path in paths:
        while "/" in path:
            path = path.rsplit("/", 1)[0]
            folders.add(path)
    return folders


_FileVersion = tuple[int, int, int, int, int]


def _file_version(info: os.stat_result) -> _FileVersion:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _version_at(path: Path) -> _FileVersion | None:
    info = _metadata(path)
    return _file_version(info) if info else None


def _require_version(path: Path, expected: _FileVersion | None) -> None:
    if _version_at(path) != expected:
        raise Stop(EXIT_USAGE, f"{path}: changed during the export")


def _inventory(root: Path, entries: list[Entry]) -> dict[str, _FileVersion]:
    """Capture only present files. Missing members are normal on resume."""
    paths = {entry.path for entry in entries}
    directories = _directories(paths)
    versions = {}

    def visit(folder: Path) -> None:
        for child in folder.iterdir():
            name = child.relative_to(root).as_posix()
            if name in directories:
                _metadata(child, directory=True)
                visit(child)
            elif name in paths or name in (STATE_FILE, MANIFEST):
                info = _metadata(child)
                if info is None:
                    raise Stop(EXIT_USAGE, f"{child}: changed during the export")
                if name != STATE_FILE:
                    versions[name] = _file_version(info)
            else:
                raise Stop(EXIT_USAGE, f"{child}: unexpected item in partial export")

    _metadata(root, directory=True)
    visit(root)
    return versions


@dataclass(frozen=True)
class _Partial:
    root: Path
    directory: os.stat_result
    marker: os.stat_result
    contents: bytes
    export_id: str | None
    entries: list[Entry]
    versions: dict[str, _FileVersion]

    def check_directory(self, root: Path) -> None:
        directory = _metadata(root, directory=True)
        if directory is None or not os.path.samestat(directory, self.directory):
            raise Stop(EXIT_USAGE, f"{root}: changed during the export")

    def check(self, root: Path | None = None) -> None:
        """A restore can replace either the folder or its marker during a wait."""
        root = root or self.root
        self.check_directory(root)
        marker = _metadata(root / STATE_FILE)
        if (
            marker is None
            or not os.path.samestat(marker, self.marker)
            or marker.st_size != len(self.contents)
            or (root / STATE_FILE).read_bytes() != self.contents
        ):
            raise Stop(EXIT_USAGE, f"{root}: changed during the export")

    def check_inventory(
        self, entries: list[Entry], versions: dict[str, _FileVersion]
    ) -> None:
        """A restore can change members during a wait or while others are hashed."""
        self.check()
        if _inventory(self.root, entries) != versions:
            raise Stop(EXIT_USAGE, f"{self.root}: changed during the export")
        self.check()


def _saved(partial: Path, instance: str | None, request: Request) -> _Partial | None:
    """Validate the request and its local inventory before any server call."""
    directory = _metadata(partial, directory=True)
    if directory is None:
        return None
    try:
        marker = _metadata(partial / STATE_FILE)
        if marker is None:
            raise ValueError
        contents = (partial / STATE_FILE).read_bytes()
        saved = json.loads(contents.decode("utf-8"))
        if (
            not isinstance(saved, dict)
            or not isinstance(saved.get("restart", False), bool)
            or saved["instance"] != instance
            or not request.matches(saved)
            or not isinstance(saved["export_id"], str)
            or not re.fullmatch(_UUID, saved["export_id"])
        ):
            raise ValueError
        manifest = partial / MANIFEST
        original = _version_at(manifest)
        entries = _entries(manifest.read_bytes()) if original else []
        versions = _inventory(partial, entries)
        if versions.get(MANIFEST) != original:
            raise ValueError
    except (OSError, ValueError, KeyError, Stop):
        raise Stop(
            EXIT_USAGE, f"{partial}: isn't a matching partial export; choose a new path"
        ) from None
    export_id = None if saved.get("restart") else saved["export_id"]
    return _Partial(partial, directory, marker, contents, export_id, entries, versions)


def _save(
    partial: Path,
    instance: str | None,
    request: Request,
    export_id: str,
    *,
    restart: bool = False,
) -> None:
    _metadata(partial, directory=True)
    write_private(
        partial / STATE_FILE,
        json.dumps(
            {
                "export_id": export_id,
                "instance": instance,
                "request_sha256": request.fingerprint(),
                "restart": restart,
            }
        ),
    )


@contextmanager
def _defer_sigint() -> Iterator[None]:
    """Deliver Ctrl-C under the original handler after job recording or publication."""
    previous = signal.getsignal(signal.SIGINT)
    if (
        not callable(previous)
        or threading.current_thread() is not threading.main_thread()
    ):
        yield
        return

    pending: tuple[int, FrameType | None] | None = None

    def defer(signum: int, frame: FrameType | None) -> None:
        nonlocal pending
        pending = signum, frame

    try:
        signal.signal(signal.SIGINT, defer)
        yield
    finally:
        signal.signal(signal.SIGINT, previous)
    if pending is not None:
        previous(*pending)


def _rename_new(source: Path, destination: Path) -> None:
    """Publish a file or directory without replacing an existing path."""
    if os.name == "nt":
        os.rename(source, destination)
        return

    # POSIX rename can silently replace an empty directory. Python doesn't
    # expose the platform flags that make the availability check atomic.
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    old, new = os.fsencode(source), os.fsencode(destination)
    if sys.platform == "darwin" and hasattr(libc, "renamex_np"):
        rename_excl = 0x4
        result = libc.renamex_np(old, new, rename_excl)
    elif sys.platform == "linux" and hasattr(libc, "renameat2"):
        at_fdcwd, rename_noreplace = -100, 1
        result = libc.renameat2(at_fdcwd, old, at_fdcwd, new, rename_noreplace)
    else:
        raise Stop(EXIT_USAGE, "This system can't safely create a partial export.")
    if result:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), destination)


def _check_disk(directory: Path, zip_output: bool) -> None:
    """Refuse a disk that can't publish the package, before the server starts work."""
    try:
        with tempfile.TemporaryDirectory(dir=directory) as name:
            source = Path(name) / "source"
            source.mkdir()
            _rename_new(source, source.with_name("renamed"))
            if zip_output and os.name != "nt":
                archive = Path(name) / "archive"
                archive.touch()
                os.link(archive, archive.with_name("linked"))
    except OSError as exc:
        raise Stop(
            EXIT_USAGE,
            f"{directory}: can't save an export here ({clean(exc.strerror)}). "
            "Please choose a folder on another disk.",
        ) from None


def _record_start(
    partial: Path,
    instance: str | None,
    request: Request,
    saved: _Partial | None,
    export_id: str,
) -> _Partial:
    """Finish recording an accepted job before propagating Ctrl-C."""
    claimed: os.stat_result | None = None

    def record() -> _Partial:
        nonlocal claimed
        if saved is None and (claimed is None or not os.path.lexists(partial)):
            # Publish the marker with its directory. Writing through partial
            # after mkdir could put the marker in someone else's directory.
            with tempfile.TemporaryDirectory(dir=partial.parent) as directory:
                staged = Path(directory) / "export"
                staged.mkdir(mode=0o700)
                _save(staged, instance, request, export_id)
                claimed = staged.lstat()
                try:
                    _rename_new(staged, partial)
                except FileExistsError:
                    raise Stop(EXIT_USAGE, f"{partial}: already exists") from None
        if saved is not None:
            current = _saved(partial, instance, request)
            if (
                current is None
                or current.entries != saved.entries
                or current.versions != saved.versions
            ):
                raise Stop(EXIT_USAGE, f"{partial}: changed during the export")
            if claimed is not None and current.export_id == export_id:
                # The interruption came after the atomic marker replacement.
                if not os.path.samestat(claimed, current.directory):
                    raise Stop(EXIT_USAGE, f"{partial}: changed during the export")
                return current
            saved.check()
            claimed = saved.directory
            _save(partial, instance, request, export_id)
        current = _saved(partial, instance, request)
        if (
            current is None
            or claimed is None
            or not os.path.samestat(claimed, current.directory)
            or current.export_id != export_id
            or current.entries != (saved.entries if saved else [])
            or current.versions != (saved.versions if saved else {})
        ):
            raise Stop(EXIT_USAGE, f"{partial}: changed during the export")
        return current

    with _defer_sigint():
        try:
            return record()
        except KeyboardInterrupt:
            # Only the atomic local write is safe to repeat, never the start request.
            record()
            raise


def _status(server: Server, export_id: str) -> tuple[int, dict[str, Any]]:
    """The HTTP status and the export's state, or for a refusal its message."""
    advice = _follow(export_id)
    response = server.request("GET", f"{EXPORTS}/{export_id}", advice=advice)
    state = _object(response)
    # A gateway's own 404 doesn't say the export is gone, and starting another
    # would repeat it.
    if state is None or (response.status_code == 404 and "detail" not in state):
        raise _unreadable(advice)
    if response.status_code != 200:
        return response.status_code, {"message": _message(response)}
    if (
        not isinstance(state.get("status"), str)
        or (state["status"] == "ready" and not isinstance(state.get("files"), int))
        or any(
            not isinstance(state.get(key) or {}, dict)
            for key in ("error", "refusal", "job")
        )
    ):
        raise _unreadable(advice)
    return 200, state


def _resume(server: Server, export_id: str | None) -> str | None:
    if export_id is None:
        return None
    status, state = _status(server, export_id)
    if status in (404, 410):
        return None
    if status != 200:
        raise Stop(EXIT_GENERIC, state["message"])
    if state["status"] in ("queued", "running", "ready"):
        return export_id
    return None


_COUNTS = (
    "datasets",
    "maps",
    "stories",
    "files",
    "bytes",
    "owned_by_others",
    "private_to_others",
)


def _confirm(server: Server, request: Request, ask: Callable[[str], bool]) -> None:
    counts = _post(server, request, dry_run=True).get("estimate")
    if not isinstance(counts, dict) or any(
        not isinstance(counts.get(name), int) for name in _COUNTS
    ):
        raise _unreadable("Nothing was exported.", EXIT_NETWORK)
    lines = [
        f"Datasets {counts['datasets']}    Maps {counts['maps']}    Stories {counts['stories']}",
        f"Files {counts['files']}    Estimated bytes {counts['bytes']}",
    ]
    owned = counts["owned_by_others"]
    if owned:
        unit = "item" if owned == 1 else "items"
        lines.append(
            f"This export includes other people's content "
            f"({owned} {unit}, {counts['private_to_others']} private)."
        )
    lines.append("Start the export?")
    if not ask("\n".join(lines)):
        raise Stop(EXIT_GENERIC, "Nothing was exported.")


_MAY_HAVE_STARTED = (
    "An export may have started. Check the server's exports before retrying; "
    "while one is queued or running, a new start is refused and names it."
)


def _post(server: Server, request: Request, *, dry_run: bool = False) -> dict[str, Any]:
    body = request.body(dry_run=True) if dry_run else request.body()
    try:
        response = server.request(
            "POST",
            EXPORTS,
            json=body,
            timeout=EXTENDED_REQUEST_TIMEOUT_SECONDS,
            advice=None if dry_run else _MAY_HAVE_STARTED,
        )
    except Stop as stop:
        message = str(stop)
        if _MAY_HAVE_STARTED not in message:
            if dry_run or stop.code != EXIT_SERVER:
                raise
            message = f"{message.rstrip('.')}. {_MAY_HAVE_STARTED}"
        raise MayHaveStarted(stop.code, message) from None
    if dry_run and 200 <= response.status_code < 300:
        return _object(response) or {}
    if 200 <= response.status_code < 300:
        started = _object(response)
        if started is None or not isinstance(started.get("id"), str):
            raise MayHaveStarted(EXIT_SERVER, str(_unreadable(_MAY_HAVE_STARTED)))
        return started
    detail = _detail(response)
    if response.status_code == 404:
        raise Stop(EXIT_GENERIC, "This server has no workspace export routes.")
    if detail.get("code") == "workspace_export_active":
        raise Stop(
            EXIT_GENERIC,
            f"Export {clean(detail.get('export_id', ''))} is already queued or "
            "running. Wait for it to end, or cancel it.",
        )
    if detail.get("code") == "workspace_selection_unknown":
        unknown = detail.get("ids")
        ids = ", ".join(map(clean, unknown if isinstance(unknown, list) else []))
        raise Stop(EXIT_USAGE, f"These ids name nothing on the server: {ids}")
    raise Stop(EXIT_GENERIC, f"Couldn't start the export: {_message(response)}")


def _wait(
    server: Server,
    export_id: str,
    describe: Callable[[str], None],
    sleep: Callable[[float], None],
    monotonic: Callable[[], float],
) -> dict[str, Any]:
    queued_since = monotonic()
    while True:
        http_status, state = _status(server, export_id)
        if http_status != 200:
            raise Stop(
                EXIT_GENERIC, f"Couldn't read export {export_id}: {state['message']}"
            )
        status = state["status"]
        if status == "ready":
            return state
        if status == "refused":
            refusal = state.get("refusal") or {}
            retry = clean(refusal.get("retry_at"))
            raise Stop(
                EXIT_BLOCKED,
                f"The server's approval rule refused export {export_id}: "
                f"{clean(refusal.get('message'))} ({clean(refusal.get('code'))})."
                + (f" Try again after {retry}." if retry else ""),
            )
        if status not in ("queued", "running"):
            error = state.get("error") or {}
            raise Stop(
                EXIT_GENERIC,
                f"Export {export_id} is {clean(status)}: "
                f"{clean(error.get('message') or 'no reason given')}",
            )
        if status == "running":
            queued_since = monotonic()
        elif monotonic() - queued_since > QUEUE_WAIT_SECONDS:
            raise Stop(
                EXIT_GENERIC,
                f"No worker has picked up export {export_id}. It stays queued; "
                "run the same command again to follow it.",
            )
        step = (state.get("job") or {}).get("current_step")
        describe(
            escape(f"Export {export_id}: {status}{f', {clean(step)}' if step else ''}")
        )
        sleep(POLL_INTERVAL_SECONDS)


# Finishing


def _save_manifest(partial: _Partial, manifest: bytes) -> None:
    target = partial.root / MANIFEST
    original = partial.versions.get(MANIFEST)
    with tempfile.TemporaryDirectory(dir=partial.root.parent) as directory:
        staged = Path(directory) / MANIFEST
        write_private(staged, manifest)
        partial.check()
        if original is None:
            try:
                _rename_new(staged, target)
            except FileExistsError:
                raise Stop(EXIT_USAGE, f"{target}: already exists") from None
        else:
            _require_version(target, original)
            os.replace(staged, target)


def _remove_old(
    partial: _Partial,
    old: list[Entry],
    new: list[Entry],
    versions: dict[str, _FileVersion],
) -> dict[str, _FileVersion]:
    """Remove only checked files and return the prefixes eligible for reuse."""
    current = {entry.path: entry.sha256 for entry in new}
    retained = {}
    for entry in old:
        version = versions.get(entry.path)
        if version is None:
            continue
        if current.get(entry.path) == entry.sha256:
            retained[entry.path] = version
        else:
            partial.check()
            path = partial.root / entry.path
            _require_version(path, version)
            path.unlink()
    obsolete = _directories({entry.path for entry in old}) - _directories(set(current))
    for name in sorted(obsolete, reverse=True):
        partial.check()
        folder = partial.root / name
        if _metadata(folder, directory=True):
            folder.rmdir()
    return retained


def _verify(root: Path, entry: Entry, copy: BinaryIO | None = None) -> _FileVersion:
    digest = hashlib.sha256()
    size, info = _hash_prefix(root / entry.path, digest, copy)
    if size != entry.size or digest.hexdigest() != entry.sha256:
        raise Stop(EXIT_GENERIC, f"{entry.path} doesn't match workspace.json.")
    return _file_version(info)


def _zip(
    partial: _Partial, entries: list[Entry], target: Path
) -> tuple[dict[str, _FileVersion], _FileVersion]:
    """Pack the exact bytes checked, publishing only to an unused name."""
    verified = {}
    # Keep the temporary archive out of a partial directory that may be moved.
    fd, temporary = tempfile.mkstemp(dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            with zipfile.ZipFile(handle, "w", zipfile.ZIP_STORED) as archive:
                for entry in entries:
                    info = zipfile.ZipInfo(entry.path, date_time=_ZIP_DATE)
                    info.create_system = 3
                    info.external_attr = (stat.S_IFREG | 0o600) << 16
                    info.file_size = entry.size
                    with archive.open(
                        info, "w", force_zip64=entry.size >= 2**31
                    ) as member:
                        verified[entry.path] = _verify(partial.root, entry, member)
            # The central directory is written when the archive closes.
            handle.flush()
            os.fsync(fd)
            written = _file_version(os.fstat(fd))
        if os.name == "nt":
            # Windows can defer the last-write timestamp until close.
            closed = _version_at(Path(temporary))
            if closed is None or closed[:3] != written[:3]:
                raise Stop(EXIT_USAGE, f"{target}: archive changed during the export")
            written = closed
        _require_unused(target)
        partial.check_inventory(entries, verified)
        if os.name == "nt":
            os.rename(temporary, target)
        else:
            os.link(temporary, target)
    finally:
        Path(temporary).unlink(missing_ok=True)

    # Linking and unlinking change ctime. Track it again after publication.
    published = _version_at(target)
    if published is None or published[:-1] != written[:-1]:
        raise Stop(EXIT_USAGE, f"{target}: archive changed during the export")
    return verified, published


def _sync_directory(path: Path) -> None:
    if os.name == "nt":
        return  # Windows does not expose directory fsync.
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | _open_flags())
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _publish(
    partial: _Partial, entries: list[Entry], output: Path, zip_output: bool
) -> Callable[[], None]:
    """Publish the package and return a check for later changes to the output."""
    partial.check()
    root = partial.root
    _inventory(root, entries)
    if zip_output:
        verified, version = _zip(partial, entries, output)
        _sync_directory(output.parent.resolve())
        _require_version(output, version)
        _remove_old(partial, entries, [], verified)
        partial.check()
        _require_version(output, version)
        (root / STATE_FILE).unlink()
        root.rmdir()
        _sync_directory(output.parent.resolve())
        return lambda: _require_version(output, version)

    folders = _directories(entry.path for entry in entries)
    for folder in sorted(folders, reverse=True):
        _sync_directory(root / folder)
    verified = {entry.path: _verify(root, entry) for entry in entries}
    _require_unused(output)
    partial.check_inventory(entries, verified)
    with _defer_sigint():
        try:
            _rename_new(root, output)
        except FileExistsError:
            raise Stop(EXIT_USAGE, f"{output}: already exists") from None
        partial.check(output)
        (output / STATE_FILE).unlink()
        _sync_directory(output)
    _sync_directory(output.parent.resolve())

    def check_directory() -> None:
        partial.check_directory(output)
        if _inventory(output, entries) != verified or os.path.lexists(
            output / STATE_FILE
        ):
            raise Stop(EXIT_USAGE, f"{output}: changed during the export")
        partial.check_directory(output)

    return check_directory


def _delete(
    server: Server, export_id: str, out: Any, check_output: Callable[[], None]
) -> bool:
    try:
        response = server.request(
            "DELETE", f"{EXPORTS}/{export_id}", before_send=check_output
        )
        if response.status_code == 200:
            return True
        problem = _message(response)
    except Stop as stop:
        problem = str(stop)
    except typer.Exit:
        problem = "request failed"
    out.warn(
        f"Couldn't confirm deletion of export {export_id} on the server ({problem}). "
        "Any remaining files are deleted when the export expires."
    )
    return False


@contextmanager
def _progress(out: Any) -> Iterator[Callable[[str], None]]:
    from rich.progress import Progress, SpinnerColumn, TextColumn

    progress = Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        disable=out.quiet or out.json_mode or not out.is_tty,
    )
    with progress:
        task = progress.add_task("Starting the export...", total=None)
        yield lambda text: progress.update(task, description=text)


def _interrupted(export_id: str | None, output: Path, finishing: bool) -> str:
    if finishing:
        return (
            f"Interrupted while finishing export {export_id}. {output} is complete "
            "if it exists; otherwise run the same command again."
        )
    if export_id is None:
        return (
            "Interrupted. If the export had started, the next run names it "
            "as already running."
        )
    return (
        f"Interrupted. Export {export_id} continues on the server. "
        "Please run the same command again to follow it and download it."
    )


def run_export(
    *,
    sdk: Callable[[], Any],
    instance: str | None,
    out: Any,
    output: Path,
    request: Request,
    zip_output: bool,
    keep_on_server: bool,
    yes: bool,
    ask: Callable[[str], bool] | None = None,
    sleep: Callable[[float], None] | None = None,
    monotonic: Callable[[], float] | None = None,
) -> int:
    """Export, download and check the package; the exit code."""
    sleep = sleep or time.sleep
    monotonic = monotonic or time.monotonic
    ask = ask or (lambda question: typer.confirm(question, default=False))
    with _locked(output):
        partial = output.with_name(output.name + PARTIAL_SUFFIX)
        saved = _saved(partial, instance, request)
        export_id = saved.export_id if saved else None
        server = Server(sdk(), instance, sleep)

        finishing = False

        def follow(message: str) -> str:
            """The message, naming the export while a rerun would resume it."""
            if export_id is None or finishing or export_id in message:
                return message
            return f"{message.rstrip('.')}. {_follow(export_id)}"

        errors = set_error_output(
            SimpleNamespace(error=lambda message: out.error(follow(message)))
        )
        try:
            _check_disk(output.parent, zip_output)
            export_id = _resume(server, export_id)
            if saved is None or export_id is None:
                if not yes:
                    if out.json_mode:
                        raise Stop(EXIT_USAGE, "Pass --yes with --json.")
                    _confirm(server, request, ask)
                if saved is not None:
                    saved.check()
                export_id = _post(server, request)["id"]
                try:
                    saved = _record_start(partial, instance, request, saved, export_id)
                except (OSError, Stop) as exc:
                    raise Stop(
                        exc.code if isinstance(exc, Stop) else EXIT_GENERIC,
                        f"{clean(exc)}. Export {export_id} has started on the "
                        "server, but this command can't follow it.",
                    ) from None

            saved.check()
            _private_dir(partial)
            downloaded = 0
            with _progress(out) as describe:
                state = _wait(server, export_id, describe, sleep, monotonic)
                manifest = _manifest(server, export_id, state)
                entries = _entries(manifest, int(state["files"]))
                saved.check_inventory(saved.entries, saved.versions)
                retained = _remove_old(saved, saved.entries, entries, saved.versions)
                _save_manifest(saved, manifest)
                for number, entry in enumerate(entries, 1):
                    describe(
                        f"Downloading {number}/{len(entries)}: {escape(clean(entry.path))}"
                    )
                    downloaded += fetch(
                        server, export_id, entry, saved, retained.get(entry.path)
                    )

            finishing = True
            entries.append(
                Entry(len(entries), MANIFEST, len(manifest), state["package_id"])
            )
            check_output = _publish(saved, entries, output, zip_output)
            deleted = not keep_on_server and _delete(
                server, export_id, out, check_output
            )
            check_output()
        except Gone:
            assert saved is not None
            saved.check()
            _save(partial, instance, request, export_id, restart=True)
            raise
        except Stop as stop:
            if stop.code not in (EXIT_AUTH, EXIT_SERVER) or isinstance(
                stop, MayHaveStarted
            ):
                raise
            raise Stop(stop.code, follow(str(stop))) from None
        except KeyboardInterrupt:
            out.error(_interrupted(export_id, output, finishing))
            return EXIT_INTERRUPTED
        finally:
            reset_error_output(errors)

    total = sum(entry.size for entry in entries)
    if out.json_mode:
        out.json(
            {
                "export_id": export_id,
                "output": str(output),
                "files": len(entries),
                "bytes": total,
                "downloaded": downloaded,
                "deleted_on_server": deleted,
                "exit_code": EXIT_OK,
            }
        )
    else:
        out.success(
            f"Export {export_id}: {len(entries)} files, {total} bytes, every "
            f"checksum verified, in {output}."
        )
    return EXIT_OK


def _ids(values: list[str] | None, option: str) -> list[str]:
    ids = []
    for value in values or []:
        try:
            ids.append(str(uuid.UUID(value)))
        except ValueError:
            raise Stop(EXIT_USAGE, f"{option} {clean(value)!r} isn't an id") from None
    return ids


@app.command("export")
def export_command(
    ctx: typer.Context,
    output: Annotated[
        Path, typer.Argument(help="Package directory, or ZIP with --zip")
    ],
    dataset: Annotated[
        Optional[list[str]], typer.Option("--dataset", help="Dataset id to export")
    ] = None,
    map_: Annotated[
        Optional[list[str]], typer.Option("--map", help="Map id to export")
    ] = None,
    story: Annotated[
        Optional[list[str]], typer.Option("--story", help="Story id to export")
    ] = None,
    no_originals: Annotated[
        bool, typer.Option("--no-originals", help="Leave out uploaded originals")
    ] = False,
    zip_output: Annotated[
        bool, typer.Option("--zip", help="Write one stored ZIP at OUTPUT")
    ] = False,
    keep_on_server: Annotated[
        bool,
        typer.Option(
            "--keep-on-server",
            help=(
                "Keep the export on the server until expiry. "
                "This doesn't preserve deleted rasters or story images."
            ),
        ),
    ] = False,
    yes: Annotated[
        bool, typer.Option("--yes", help="Don't ask before starting")
    ] = False,
    json_: Annotated[
        bool, typer.Option("--json", help="Machine-readable JSON output")
    ] = False,
) -> None:
    """Export this server's workspace, or the chosen items, as a package.

    With no --dataset, --map or --story the whole workspace is exported. A map
    or story brings in what it needs.
    """
    state = ctx.find_root().obj
    out = state.output
    out.json_mode = out.json_mode or json_
    try:
        selection = (
            _ids(dataset, "--dataset") + _ids(map_, "--map") + _ids(story, "--story")
        )
        code = run_export(
            sdk=state.sdk,
            instance=state.active_instance(),
            out=out,
            output=output,
            request=Request(selection or None, not no_originals),
            zip_output=zip_output,
            keep_on_server=keep_on_server,
            yes=yes,
        )
    except OSError as exc:
        out.error(f"Couldn't write the workspace package: {clean(exc)}")
        raise typer.Exit(EXIT_GENERIC) from None
    except Stop as stop:
        if out.json_mode and isinstance(stop, MayHaveStarted):
            out.json({"ok": False, "status": "unreadable", "error": str(stop)})
        out.error(str(stop))
        raise typer.Exit(stop.code) from None
    except KeyboardInterrupt:
        out.error("Interrupted.")
        raise typer.Exit(EXIT_INTERRUPTED) from None
    raise typer.Exit(code)
