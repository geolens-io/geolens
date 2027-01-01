"""`geolens workspace export`, against an offline server double."""

from __future__ import annotations

import errno
import functools
import hashlib
import json
import multiprocessing
import os
import signal
import stat
import subprocess
import sys
import zipfile
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from rich.text import Text
from typer.testing import CliRunner

from geolens_cli import config, main, workspace_export
from geolens_cli._sdk_helpers import EXIT_NETWORK, EXTENDED_REQUEST_TIMEOUT_SECONDS
from geolens_cli.workspace_export import EXPORTS, PARTIAL_SUFFIX, STATE_FILE

from .conftest import GEOLENS_INSTANCE
from .sdk_fake import FakeGeoLens

ID = "6f1c2d3e-4b5a-4c6d-8e7f-9a0b1c2d3e4f"
RETRY_AT = "2030-05-01T12:30:00+00:00"
DATASET = "0b7c8f1e-6a8d-4f53-9b4e-2f4c1a9d7e11"
RASTER = b"raster bytes " * 500
ESTIMATE = {
    "datasets": 3,
    "maps": 1,
    "stories": 0,
    "files": 9,
    "bytes": 4096,
    "owned_by_others": 2,
    "private_to_others": 1,
}


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _package(extra: dict[str, bytes] | None = None) -> dict[str, bytes]:
    """A package's files by path, ``workspace.json`` last."""
    files = {
        f"objects/datasets/{DATASET}.json": b'{"id": "d"}',
        f"files/{_sha(RASTER)}": RASTER,
        "report.json": b'{"entries": []}',
        **(extra or {}),
    }
    manifest = {
        "format_version": "1.0",
        "files": [
            {"path": path, "roles": ["x"], "size": len(data), "sha256": _sha(data)}
            for path, data in files.items()
        ],
    }
    return {**files, "workspace.json": json.dumps(manifest).encode()}


class Fake(FakeGeoLens):
    """A FakeGeoLens whose routes may also answer with an ``httpx.Response``."""

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix(self.base_path)
        reply = self.routes.get(f"{request.method} {path}")
        if callable(reply) and getattr(reply, "raw", False):
            self.seen.append(request)
            return reply(request)
        return super().handle(request)


def raw(handler):
    handler.raw = True
    return handler


class Server:
    """The export routes; ``files`` is what each position serves."""

    def __init__(self, fake: Fake, files: dict[str, bytes] | None = None):
        self.fake = fake
        self.package = files or _package()
        self.served = list(self.package.values())
        self.statuses = ["queued", "running", "ready"]
        self.starts: list[dict] = []
        self.estimates: list[dict] = []
        self.estimate_timeouts: list[float] = []
        self.ranges: list[str | None] = []
        self.deleted = 0
        fake.routes[f"POST {EXPORTS}"] = self._post
        fake.routes[f"GET {EXPORTS}/{ID}"] = self._state
        fake.routes[f"DELETE {EXPORTS}/{ID}"] = self._delete
        for position in range(len(self.package)):
            fake.routes[f"GET {EXPORTS}/{ID}/files/{position}"] = raw(
                functools.partial(self._file, position)
            )

    def _post(self, request):
        body = request.json()
        if body.get("dry_run"):
            self.estimates.append(body)
            self.estimate_timeouts.append(request.timeout["read"])
            return {"estimate": ESTIMATE}
        self.starts.append(body)
        return (202, {"id": ID, "status": "queued", "estimate": ESTIMATE})

    def _state(self, _request):
        status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        return {
            "id": ID,
            "status": status,
            "files": len(self.package),
            "manifest_position": len(self.package) - 1,
            "package_id": _sha(self.package["workspace.json"]),
            "error": {"code": "table_changed", "message": "A table changed."},
            "refusal": {
                "code": "not_now",
                "message": "Wait for approval.",
                "retry_at": RETRY_AT,
            },
            "job": {"current_step": None},
        }

    def _delete(self, _request):
        self.deleted += 1
        return {"id": ID, "status": "expired"}

    def _file(self, position, request: httpx.Request) -> httpx.Response:
        data = self.served[position]
        etag = f'"{_sha(list(self.package.values())[position])}"'
        asked = request.headers.get("range")
        self.ranges.append(asked)
        if asked and request.headers.get("if-range") == etag:
            start = int(asked.removeprefix("bytes=").rstrip("-"))
            return httpx.Response(
                206,
                content=data[start:],
                headers={
                    "etag": etag,
                    "content-range": f"bytes {start}-{len(data) - 1}/{len(data)}",
                },
            )
        return httpx.Response(200, content=data, headers={"etag": etag})


@pytest.fixture
def server(monkeypatch, tmp_xdg_home, tmp_path):
    return _mock_server(monkeypatch, tmp_path)


def _mock_server(monkeypatch, tmp_path):
    import geolens

    # Spawned workers do not inherit the parent fixture's resolver.
    monkeypatch.setattr(
        config, "user_config_dir", lambda appname, **kw: str(tmp_path / appname)
    )
    fake = Fake(GEOLENS_INSTANCE)
    monkeypatch.setenv("GEOLENS_INSTANCE", GEOLENS_INSTANCE)
    monkeypatch.setenv("GEOLENS_TOKEN", fake.token)
    monkeypatch.setattr(
        geolens,
        "GeolensClient",
        functools.partial(
            geolens.GeolensClient,
            httpx_args={"transport": httpx.MockTransport(fake.handle)},
        ),
    )
    monkeypatch.setattr(workspace_export.time, "sleep", lambda _s: None)
    monkeypatch.chdir(tmp_path)
    return Server(fake)


def _run(runner, *args, input=None):
    return runner.invoke(main.app, ["workspace", "export", *args], input=input)


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


def _tree(root: Path) -> dict[str, bytes]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def test_workspace_help_lists_export(runner):
    result = runner.invoke(main.app, ["workspace", "--help"])

    assert result.exit_code == 0
    assert "export" in result.output


def test_keep_on_server_help_explains_retention(runner):
    result = _run(runner, "--help")

    assert result.exit_code == 0
    # Typer colors its help when GITHUB_ACTIONS is set.
    help_text = " ".join(Text.from_ansi(result.output).plain.replace("│", " ").split())
    assert "--keep-on-server" in help_text
    assert "until expiry" in help_text
    assert "doesn't preserve deleted rasters or story images" in help_text


def test_workspace_import_is_unavailable(runner):
    result = runner.invoke(main.app, ["workspace", "import", "pkg"])

    assert result.exit_code == 2
    assert "No such command 'import'" in result.output


def test_an_export_is_downloaded_checked_and_deleted_on_the_server(
    runner, server, tmp_path
):
    result = _run(runner, "pkg", "--yes", "--dataset", DATASET)

    assert result.exit_code == 0, result.output
    package = tmp_path / "pkg"
    assert _tree(package) == server.package
    if os.name != "nt":
        assert _mode(package) == 0o700
        for path in package.rglob("*"):
            assert _mode(path) == (0o700 if path.is_dir() else 0o600), path
    assert not (tmp_path / f"pkg{PARTIAL_SUFFIX}").exists()
    assert server.starts == [{"selection": [DATASET], "include_originals": True}]
    assert server.estimates == []
    assert server.deleted == 1


def test_progress_prints_markup_in_a_step_as_text(monkeypatch, capsys):
    step = "x[/b][link=https://example.invalid]y"
    states = iter(
        [{"status": "running", "job": {"current_step": step}}, {"status": "ready"}]
    )
    monkeypatch.setattr(workspace_export, "_status", lambda *args: (200, next(states)))
    monkeypatch.setenv("COLUMNS", "200")
    out = SimpleNamespace(quiet=False, json_mode=False, is_tty=True)

    with workspace_export._progress(out) as describe:
        workspace_export._wait(None, "e1", describe, lambda _: None, lambda: 0.0)

    assert f"Export e1: running, {step}" in capsys.readouterr().out


def test_keep_on_server_and_no_originals(runner, server, tmp_path):
    result = _run(runner, "pkg", "--yes", "--keep-on-server", "--no-originals")

    assert result.exit_code == 0, result.output
    assert server.starts == [{"selection": None, "include_originals": False}]
    assert server.deleted == 0


@pytest.mark.parametrize("flags", [[], ["--quiet"]], ids=["ordinary", "quiet"])
@pytest.mark.parametrize(("owned", "items"), [(1, "1 item"), (2, "2 items")])
def test_the_confirmation_shows_others_content_and_no_starts_nothing(
    runner, server, tmp_path, monkeypatch, flags, owned, items
):
    monkeypatch.setitem(ESTIMATE, "owned_by_others", owned)
    args = [*flags, "workspace", "export", "pkg"]
    result = runner.invoke(main.app, args, input="n\n")

    assert result.exit_code == 1, result.output
    assert server.starts == []
    assert not (tmp_path / f"pkg{PARTIAL_SUFFIX}").exists()
    assert server.estimate_timeouts == [EXTENDED_REQUEST_TIMEOUT_SECONDS]

    accepted = runner.invoke(main.app, args, input="y\n")

    for output in (result.output, accepted.output):
        assert output.count("Datasets 3    Maps 1    Stories 0") == 1
        assert output.count("Files 9    Estimated bytes 4096") == 1
        assert output.count(f"other people's content ({items}, 1 private)") == 1
        assert output.count("Start the export?") == 1
    assert accepted.exit_code == 0, accepted.output
    assert len(server.starts) == 1


@pytest.mark.parametrize(
    ("operation", "flags"),
    [
        ("rename", []),
        pytest.param(
            "link",
            ["--zip"],
            marks=pytest.mark.skipif(os.name == "nt", reason="Windows renames"),
        ),
    ],
)
def test_a_disk_that_cant_publish_is_refused_before_starting(
    runner, server, tmp_path, monkeypatch, operation, flags
):
    def unsupported(*_args):
        raise OSError(errno.ENOTSUP, "Operation not supported")

    if operation == "rename":
        monkeypatch.setattr(workspace_export, "_rename_new", unsupported)
    else:
        monkeypatch.setattr(os, "link", unsupported)
    result = _run(runner, "pkg", "--yes", *flags)

    assert result.exit_code == 2, result.output
    assert "Operation not supported" in result.stderr
    assert server.starts == []
    assert not (tmp_path / f"pkg{PARTIAL_SUFFIX}").exists()


@pytest.mark.skipif(os.name == "nt", reason="Windows renames")
def test_resuming_as_a_zip_checks_the_disk_before_downloading(
    runner, server, tmp_path, monkeypatch
):
    server.package["workspace.json"] = b"{}"
    assert _run(runner, "pkg", "--yes").exit_code != 0
    seen = len(server.fake.seen)

    def unsupported(*_args):
        raise OSError(errno.ENOTSUP, "Operation not supported")

    monkeypatch.setattr(os, "link", unsupported)
    result = _run(runner, "pkg", "--yes", "--zip")

    assert result.exit_code == 2, result.output
    assert len(server.fake.seen) == seen
    assert (tmp_path / f"pkg{PARTIAL_SUFFIX}").is_dir()


def test_a_start_that_cant_be_recorded_names_the_export(runner, server, monkeypatch):
    def full(*_args):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(workspace_export, "_save", full)
    result = _run(runner, "pkg", "--yes")

    assert result.exit_code == 1, result.output
    assert len(server.starts) == 1
    assert "No space left on device" in result.stderr
    assert ID in result.stderr


def test_json_needs_yes(runner, server):
    result = _run(runner, "pkg", "--json")

    assert result.exit_code == 2
    assert result.stdout == ""
    assert server.fake.seen == []


@pytest.mark.parametrize(
    "args",
    [
        ("--json", "workspace", "export", "pkg", "--yes"),
        ("workspace", "export", "pkg", "--yes", "--json"),
    ],
    ids=["global-json", "local-json"],
)
def test_start_timeout_reports_json_on_stderr(runner, server, args):
    def timeout(_request):
        raise httpx.ReadTimeout("timeout")

    server.fake.routes[f"POST {EXPORTS}"] = timeout
    result = runner.invoke(main.app, args)

    assert result.exit_code == EXIT_NETWORK
    assert json.loads(result.stdout)["status"] == "unreadable"
    error = json.loads(result.stderr)
    assert error["ok"] is False
    assert error["error"].startswith("Request timed out. An export may have started")

    human = _run(runner, "pkg", "--yes")
    assert human.exit_code == EXIT_NETWORK
    assert human.stderr == f"Error: {error['error']}\n"


@pytest.mark.parametrize(
    ("error", "code", "uncertain"),
    [
        (httpx.ReadError, 4, True),
        (httpx.RemoteProtocolError, 4, True),
        (httpx.DecodingError, 5, True),
        (httpx.ConnectError, 4, False),
    ],
)
def test_a_lost_start_says_an_export_may_exist_unless_it_never_left(
    runner, server, error, code, uncertain
):
    def lost(_request):
        raise error("lost")

    server.fake.routes[f"POST {EXPORTS}"] = lost
    result = _run(runner, "pkg", "--yes", "--json")

    assert result.exit_code == code, result.output
    assert ("may have started" in json.loads(result.stderr)["error"]) == uncertain
    if uncertain:
        assert json.loads(result.stdout)["status"] == "unreadable"
    else:
        assert result.stdout == ""
        human = _run(runner, "pkg", "--yes")
        assert human.exit_code == EXIT_NETWORK
        assert human.stderr == f"Error: Network error: {error.__name__}\n"


@pytest.mark.parametrize(
    "estimate",
    [{}, {"estimate": {}}, {"estimate": "x"}, {"estimate": {**ESTIMATE, "maps": None}}],
    ids=["none", "empty", "text", "null-count"],
)
def test_a_misshapen_estimate_starts_nothing(runner, server, estimate):
    server.fake.routes[f"POST {EXPORTS}"] = (200, estimate)
    result = _run(runner, "pkg", input="y\n")

    assert result.exit_code == EXIT_NETWORK, result.output
    assert isinstance(result.exception, SystemExit)
    assert "Nothing was exported" in result.stderr


@pytest.mark.parametrize("status", [200, 201, 202])
def test_an_unreadable_estimate_does_not_say_an_export_started(runner, server, status):
    server.fake.routes[f"POST {EXPORTS}"] = httpx.Response(
        status, text="<html>reply-marker</html>"
    )
    result = _run(runner, "pkg", input="y\n")

    assert result.exit_code == EXIT_NETWORK, result.output
    assert "could not be read. Nothing was exported." in result.stderr
    assert "may have started" not in result.output
    assert len(server.fake.seen) == 1


@pytest.mark.parametrize(
    "change",
    [
        {"status": None},
        {"status": "ready", "files": None},
        {"status": "failed", "error": "x"},
        {"status": "refused", "refusal": ["x"]},
        {"status": "running", "job": "x"},
    ],
    ids=["status", "files", "error", "refusal", "job"],
)
def test_a_misshapen_status_names_the_export(runner, server, change):
    server.fake.routes[f"GET {EXPORTS}/{ID}"] = lambda request: {
        **server._state(request),
        **change,
    }
    result = _run(runner, "pkg", "--yes")

    assert result.exit_code == 5, result.output
    assert isinstance(result.exception, SystemExit)
    assert "could not be read" in result.stderr and ID in result.stderr


def test_a_download_that_cannot_be_decoded_is_not_a_traceback(runner, server):
    @raw
    def corrupt(_request):
        data = server.served[0]
        return httpx.Response(
            200,
            headers={"etag": f'"{_sha(data)}"', "content-encoding": "gzip"},
            stream=httpx.ByteStream(b"not gzip"),
        )

    server.fake.routes[f"GET {EXPORTS}/{ID}/files/0"] = corrupt
    result = _run(runner, "pkg", "--yes")

    assert result.exit_code == EXIT_NETWORK, result.output
    assert isinstance(result.exception, SystemExit)
    assert ID in result.stderr


@pytest.mark.parametrize("json_mode", [False, True], ids=["text", "json"])
@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(202, text="<html>reply-marker</html>"),
        httpx.Response(202, json=["reply-marker"]),
        httpx.Response(202, json={"status": "reply-marker"}),
        httpx.Response(200, text="<html>reply-marker</html>"),
        httpx.Response(502, text="<html>reply-marker</html>"),
        httpx.Response(524, text="<html>reply-marker</html>"),
    ],
    ids=["html-202", "list-202", "no-id-202", "html-200", "html-502", "html-524"],
)
def test_a_start_with_an_unreadable_reply_says_it_may_have_started(
    runner, server, reply, json_mode
):
    server.fake.routes[f"POST {EXPORTS}"] = reply
    result = _run(runner, "pkg", "--yes", *(["--json"] if json_mode else []))

    assert result.exit_code == 5, result.output
    assert isinstance(result.exception, SystemExit)
    assert "may have started" in result.stderr
    assert "before retrying" in result.stderr
    assert "reply-marker" not in result.output
    assert len(server.fake.seen) == 1


def _dropped(_request):
    raise httpx.ReadError("no reply")


def _undecodable(_request):
    raise httpx.DecodingError("bad body")


@pytest.mark.parametrize("json_mode", [False, True], ids=["text", "json"])
@pytest.mark.parametrize(
    ("reply", "code"),
    [
        (httpx.Response(200, text="<html>reply-marker</html>"), 5),
        (httpx.Response(502, text="<html>reply-marker</html>"), 5),
        (httpx.Response(400, text="<html>reply-marker</html>"), 5),
        (httpx.Response(404, text="<html>reply-marker</html>"), 5),
        (httpx.Response(404, json={"message": "reply-marker"}), 5),
        (httpx.Response(409, text="<html>reply-marker</html>"), 5),
        (httpx.Response(401, text="<html>reply-marker</html>"), 3),
        (_dropped, 4),
        (_undecodable, 5),
    ],
    ids=[
        *("200", "502", "400", "404", "gateway-404", "409", "401"),
        *("dropped", "undecodable"),
    ],
)
def test_an_unreadable_status_names_the_export_and_a_rerun_resumes_it(
    runner, server, reply, code, json_mode
):
    route = f"GET {EXPORTS}/{ID}"
    server.fake.routes[route] = reply
    # The first run reads the status while waiting, the second while resuming.
    for _ in range(2):
        result = _run(runner, "pkg", "--yes", *(["--json"] if json_mode else []))

        assert result.exit_code == code, result.output
        assert isinstance(result.exception, SystemExit)
        error = json.loads(result.stderr)["error"] if json_mode else result.stderr
        assert ID in error
        assert "reply-marker" not in result.output

    server.fake.routes[route] = server._state
    assert _run(runner, "pkg", "--yes").exit_code == 0
    assert len(server.starts) == 1


def test_an_unreadable_estimate_starts_nothing(runner, server):
    server.fake.routes[f"POST {EXPORTS}"] = httpx.Response(200, text="<html></html>")
    result = _run(runner, "pkg", input="y\n")

    assert result.exit_code == EXIT_NETWORK, result.output
    assert "Nothing was exported" in result.stderr


def test_zip_packs_the_checked_files_without_folder_entries(runner, server, tmp_path):
    sibling = tmp_path / ".pkg.zip.tmp"
    sibling.write_bytes(b"unrelated archive")
    result = _run(runner, "pkg.zip", "--yes", "--zip")

    assert sibling.read_bytes() == b"unrelated archive"
    assert result.exit_code == 0, result.output
    archive_path = tmp_path / "pkg.zip"
    if os.name != "nt":
        assert _mode(archive_path) == 0o600
    with zipfile.ZipFile(archive_path) as archive:
        infos = archive.infolist()
        assert [info.filename for info in infos] == list(server.package)
        assert all(info.compress_type == zipfile.ZIP_STORED for info in infos)
        assert {
            name: archive.read(name) for name in archive.namelist()
        } == server.package
    assert not (tmp_path / f"pkg.zip{PARTIAL_SUFFIX}").exists()


@pytest.mark.parametrize("options", [(), ("--zip",)])
def test_delete_waits_for_the_complete_package_to_reach_disk(
    runner, server, tmp_path, monkeypatch, options
):
    output = tmp_path / "pkg"
    synced = []
    fsync = os.fsync

    def record(fd):
        fsync(fd)
        info = os.fstat(fd)
        if os.path.samestat(info, tmp_path.stat()) and not output.exists():
            return
        synced.append((info.st_dev, info.st_ino, info.st_size))

    def delete(request):
        paths = [output]
        if not options:
            paths.extend(output.rglob("*"))
        if os.name != "nt":
            paths.append(tmp_path)
        for path in paths:
            info = path.stat()
            if os.name == "nt" and path.is_dir():
                continue
            assert (info.st_dev, info.st_ino, info.st_size) in synced, path
        return server._delete(request)

    monkeypatch.setattr(os, "fsync", record)
    server.fake.routes[f"DELETE {EXPORTS}/{ID}"] = delete
    result = _run(runner, "pkg", "--yes", *options)

    assert result.exit_code == 0, result.exception
    assert server.deleted == 1


@pytest.mark.parametrize("failure", ["member", "zip", "nested"])
def test_writeback_failure_keeps_the_partial_and_server_copy(
    runner, server, tmp_path, monkeypatch, failure
):
    if failure == "nested" and os.name == "nt":
        pytest.skip("Windows does not support directory fsync")
    partial = tmp_path / f"pkg{PARTIAL_SUFFIX}"
    options = ["--zip"] if failure == "zip" else []
    fsync = os.fsync

    def fail_writeback(fd):
        info = os.fstat(fd)
        if failure == "zip":
            # Only the archive is larger than the largest member.
            fail = stat.S_ISREG(info.st_mode) and info.st_size > len(RASTER)
        else:
            path = partial / (
                "objects/datasets" if failure == "nested" else "report.json"
            )
            fail = path.exists() and os.path.samestat(info, path.stat())
        if fail:
            raise OSError(errno.ENOSPC, "delayed allocation failed")
        fsync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fail_writeback)
        # The second attempt reuses the complete files left by the first.
        for _ in range(2):
            result = _run(runner, "pkg", "--yes", *options)
            assert (
                result.exit_code == 1 and "delayed allocation failed" in result.output
            )
            assert not (tmp_path / "pkg").exists()
            assert (partial / STATE_FILE).is_file()
            assert server.deleted == 0

    server.ranges.clear()
    result = _run(runner, "pkg", "--yes", *options)
    assert result.exit_code == 0, result.output
    assert server.ranges == [None]  # Only the manifest.
    assert len(server.starts) == server.deleted == 1


@pytest.mark.skipif(os.name == "nt", reason="Windows does not support directory fsync")
@pytest.mark.parametrize("options", [(), ("--zip",)])
def test_failed_sync_of_published_name_keeps_the_server_copy(
    runner, server, tmp_path, monkeypatch, options
):
    output = tmp_path / "pkg"
    fsync = os.fsync

    def fail_placement(fd):
        if output.exists() and os.path.samestat(os.fstat(fd), tmp_path.stat()):
            raise OSError(errno.EIO, "directory write failed")
        fsync(fd)

    monkeypatch.setattr(os, "fsync", fail_placement)
    result = _run(runner, "pkg", "--yes", *options)

    assert result.exit_code == 1 and "directory write failed" in result.output
    assert server.deleted == 0
    if options:
        files = _tree(tmp_path / f"pkg{PARTIAL_SUFFIX}")
        assert json.loads(files.pop(STATE_FILE))["export_id"] == ID
        assert files == server.package
        with zipfile.ZipFile(output) as archive:
            assert {
                name: archive.read(name) for name in archive.namelist()
            } == server.package
    else:
        assert _tree(output) == server.package


@pytest.mark.parametrize("when", ["publication", "sync", "cleanup"])
def test_replacing_the_published_zip_preserves_the_server_job(
    runner, server, tmp_path, monkeypatch, when
):
    partial = tmp_path / f"pkg{PARTIAL_SUFFIX}"
    output = tmp_path / "pkg"
    moved = tmp_path / "moved"

    def replace():
        info = output.stat()
        output.rename(moved)
        output.write_bytes(b"x" * info.st_size)
        os.utime(output, ns=(info.st_atime_ns, info.st_mtime_ns))

    operation = "rename" if os.name == "nt" else "link"
    publish = getattr(os, operation)
    sync = workspace_export._sync_directory
    unlink = Path.unlink

    def replace_at_publication(source, destination, *args, **kwargs):
        publish(source, destination, *args, **kwargs)
        if Path(destination).absolute() == output:
            replace()

    def replace_at_sync(path):
        sync(path)
        if output.exists() and not moved.exists():
            replace()

    def replace_during_cleanup(path, *args, **kwargs):
        unlink(path, *args, **kwargs)
        if path.absolute() == partial / "report.json":
            replace()

    with monkeypatch.context() as patch:
        if when == "publication":
            patch.setattr(os, operation, replace_at_publication)
        elif when == "sync":
            patch.setattr(workspace_export, "_sync_directory", replace_at_sync)
        else:
            patch.setattr(Path, "unlink", replace_during_cleanup)
        result = _run(runner, "pkg", "--yes", "--zip")

    assert output.read_bytes() == b"x" * moved.stat().st_size
    assert server.deleted == 0 and result.exit_code == 2
    if when != "cleanup":
        files = _tree(partial)
        assert json.loads(files.pop(STATE_FILE))["export_id"] == ID
        assert files == server.package
    output.rename(tmp_path / "replacement")
    retry = _run(runner, "pkg", "--yes", "--zip")
    assert retry.exit_code == 0, retry.output
    assert len(server.starts) == server.deleted == 1


@pytest.mark.parametrize("options", [(), ("--zip",)])
@pytest.mark.parametrize("keep", [False, True])
def test_changed_output_at_handoff_is_never_reported_as_verified(
    runner, server, tmp_path, monkeypatch, options, keep
):
    output = tmp_path / "pkg"
    sync = workspace_export._sync_directory

    def edit_after_sync(path):
        sync(path)
        if output.exists() and not (tmp_path / f"pkg{PARTIAL_SUFFIX}").exists():
            target = output if options else output / "report.json"
            target.write_bytes(b"changed")

    monkeypatch.setattr(workspace_export, "_sync_directory", edit_after_sync)
    args = ["--keep-on-server"] if keep else []
    result = _run(runner, "pkg", "--yes", *options, *args)
    assert result.exit_code == 2 and server.deleted == 0
    assert "checksum verified" not in result.output


@pytest.mark.parametrize("status", [429, 503])
def test_zip_moved_during_delete_prevents_retry_and_success(
    runner, server, tmp_path, status
):
    output = tmp_path / "pkg"

    def move_while_waiting(request):
        if output.exists():
            output.rename(tmp_path / "moved")
            return (status, {"detail": "try later"}, {"Retry-After": "1"})
        return server._delete(request)

    server.fake.routes[f"DELETE {EXPORTS}/{ID}"] = move_while_waiting
    result = _run(runner, "pkg", "--yes", "--zip")
    assert server.deleted == 0 and result.exit_code == 2
    assert (tmp_path / "moved").is_file()


def test_a_file_that_doesnt_match_fails_and_keeps_the_server_copy(
    runner, server, tmp_path
):
    server.served[1] = RASTER[:-1] + b"X"

    result = _run(runner, "pkg", "--yes")

    assert result.exit_code == 1
    assert "doesn't match workspace.json" in result.output
    assert not (tmp_path / "pkg").exists()
    assert server.deleted == 0


def test_a_short_file_is_resumed_with_a_range(runner, server, tmp_path):
    partial = tmp_path / f"pkg{PARTIAL_SUFFIX}"
    first = _run(runner, "pkg", "--yes", "--keep-on-server")
    assert first.exit_code == 0
    os.rename(tmp_path / "pkg", partial)
    raster = partial / f"files/{_sha(RASTER)}"
    raster.write_bytes(RASTER[:100])
    (partial / STATE_FILE).write_text(
        json.dumps(
            {
                "export_id": ID,
                "instance": GEOLENS_INSTANCE,
                "request": {"selection": None, "include_originals": True},
            }
        )
    )
    server.ranges.clear()

    result = _run(runner, "pkg", "--yes")

    assert result.exit_code == 0, result.output
    assert (tmp_path / "pkg" / f"files/{_sha(RASTER)}").read_bytes() == RASTER
    # The state file pointed at the same export, so none was started.
    assert len(server.starts) == 1
    # Two files on disk matched and weren't fetched; the raster resumed.
    assert server.ranges == [None, "bytes=100-"]


def test_a_package_path_outside_the_grammar_is_refused(runner, server, tmp_path):
    server.package = _package({"../escape": b"x"})
    server.served = list(server.package.values())
    for position in range(len(server.package)):
        server.fake.routes[f"GET {EXPORTS}/{ID}/files/{position}"] = raw(
            functools.partial(server._file, position)
        )

    (tmp_path / "out").mkdir()

    result = _run(runner, "out/pkg", "--yes")

    assert result.exit_code == 1
    assert "may not hold" in result.output
    assert not (tmp_path / "out" / "escape").exists()
    assert not (tmp_path / "escape").exists()


def test_a_link_in_the_output_is_refused(runner, server, tmp_path):
    partial = tmp_path / f"pkg{PARTIAL_SUFFIX}"
    partial.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (partial / "files").symlink_to(elsewhere)

    result = _run(runner, "pkg", "--yes")

    assert result.exit_code == 2
    assert list(elsewhere.iterdir()) == []


def test_retry_after_is_honoured(runner, server, monkeypatch):
    waits = []
    monkeypatch.setattr(workspace_export.time, "sleep", waits.append)
    answers = [(429, {"detail": "slow down"}, {"Retry-After": "7"})]
    post = server._post

    def limited(request):
        return answers.pop(0) if answers else post(request)

    server.fake.routes[f"POST {EXPORTS}"] = limited

    result = _run(runner, "pkg", "--yes")

    assert result.exit_code == 0, result.output
    assert 7.0 in waits


@pytest.mark.parametrize("delay", ["300", "Thu, 01 Jan 2099 00:00:00 GMT"])
def test_long_retry_after_stops_before_repeating_the_post(
    runner, server, monkeypatch, delay
):
    waits = []
    monkeypatch.setattr(workspace_export.time, "sleep", waits.append)
    server.fake.routes[f"POST {EXPORTS}"] = (
        429,
        {"detail": "Slow down."},
        {"Retry-After": delay},
    )

    result = _run(runner, "pkg", "--yes")

    assert len(server.fake.seen) == 1
    assert waits == []
    assert result.exit_code == 1 and delay in result.output
    assert "Try again" in result.output


def test_a_refusal_by_the_approval_rule_exits_6(runner, server):
    server.fake.routes[f"POST {EXPORTS}"] = (
        403,
        {"detail": {"code": "needs_approval", "message": "Ask the data steward."}},
        {"Retry-After": "120"},
    )

    result = _run(runner, "pkg", "--yes")

    assert result.exit_code == 6
    assert "needs_approval" in result.output and "120 seconds" in result.output


@pytest.mark.parametrize(
    "code", ["api_key_scope", "password_change_required", "workspace_export_not_yours"]
)
def test_a_403_that_isnt_a_refusal_exits_3(runner, server, code):
    server.fake.routes[f"POST {EXPORTS}"] = (
        403,
        {"detail": {"code": code, "message": "No."}},
    )

    assert _run(runner, "pkg", "--yes").exit_code == 3


def test_an_active_export_is_named(runner, server):
    other = "11111111-2222-4333-8444-555555555555"
    server.fake.routes[f"POST {EXPORTS}"] = (
        409,
        {
            "detail": {
                "code": "workspace_export_active",
                "message": "m",
                "export_id": other,
            }
        },
    )

    result = _run(runner, "pkg", "--yes")

    assert result.exit_code == 1
    assert other in result.output


@pytest.mark.parametrize(
    ("status", "code", "text"),
    [("failed", 1, "A table changed."), ("refused", 6, "not_now")],
)
def test_an_export_that_ends_otherwise_says_why(runner, server, status, code, text):
    server.statuses = [status]

    result = _run(runner, "pkg", "--yes")

    assert result.exit_code == code
    assert text in result.output
    if status == "refused":
        assert RETRY_AT in result.output


@pytest.mark.parametrize("position", [1, 3], ids=["raster", "manifest"])
def test_gone_file_restarts_a_ready_export_reusing_local_files(
    runner, server, tmp_path, position
):
    route = f"GET {EXPORTS}/{ID}/files/{position}"
    server.fake.routes[route] = (
        410,
        {
            "detail": {
                "code": "workspace_file_gone"
                if position == 1
                else "workspace_export_expired",
                "message": "Run it again.",
            }
        },
    )

    result = _run(runner, "pkg", "--yes")

    assert result.exit_code == 1
    assert "Run it again" in result.output
    assert server.deleted == 0
    assert server.statuses == ["ready"]

    new_id = "11111111-2222-4333-8444-555555555555"

    def start(request):
        status, data = server._post(request)
        return status, {**data, "id": new_id}

    server.fake.routes[f"POST {EXPORTS}"] = start
    server.fake.routes[f"GET {EXPORTS}/{new_id}"] = server._state
    server.fake.routes[f"DELETE {EXPORTS}/{new_id}"] = server._delete
    requested = []

    @raw
    def download(request):
        index = int(request.url.path.rsplit("/", 1)[1])
        requested.append(index)
        return server._file(index, request)

    for index in range(len(server.package)):
        server.fake.routes[f"GET {EXPORTS}/{new_id}/files/{index}"] = download

    retry = _run(runner, "pkg", "--yes")
    assert retry.exit_code == 0, retry.output
    assert len(server.starts) == 2
    assert requested == ([3, 1, 2] if position == 1 else [3, 0, 1, 2])
    assert _tree(tmp_path / "pkg") == server.package
    assert server.deleted == 1


def _after_partial_operation(patch, method, action):
    if method == "publish":
        publish = workspace_export._rename_new

        def publish_once(source, destination):
            publish(source, destination)
            if destination.name == f"pkg{PARTIAL_SUFFIX}":
                patch.setattr(workspace_export, "_rename_new", publish)
                action(destination)

        patch.setattr(workspace_export, "_rename_new", publish_once)
        return

    lstat = Path.lstat

    def once(path):
        result = lstat(path)
        if path.name == f"pkg{PARTIAL_SUFFIX}":
            patch.setattr(Path, method, lstat)
            action(path)
        return result

    patch.setattr(Path, method, once)


def _interrupt_directory_claim(tmp_path, method, replacement=None):
    runner = CliRunner()
    with pytest.MonkeyPatch.context() as patch:
        server = _mock_server(patch, tmp_path)

        def interrupt(path):
            if replacement is not None:
                path.rename(tmp_path / "original")
                path.mkdir()
                for name, contents in replacement.items():
                    (path / name).write_bytes(contents)
            signal.raise_signal(signal.SIGINT)

        _after_partial_operation(patch, method, interrupt)
        signal.signal(signal.SIGINT, signal.default_int_handler)
        stopped = _run(runner, "pkg", "--yes")
        assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
        assert server.deleted == 0
        if replacement is not None:
            partial = tmp_path / f"pkg{PARTIAL_SUFFIX}"
            assert partial.is_dir() and _tree(partial) == replacement
            original = tmp_path / "original" / STATE_FILE
            assert json.loads(original.read_text(encoding="utf-8"))["export_id"] == ID
            assert stopped.exit_code == 2, stopped.output
            assert len(server.starts) == 1
            return
        assert stopped.exit_code == 130, stopped.output
        assert ID in stopped.output

        resumed = _run(runner, "pkg", "--yes")
        assert resumed.exit_code == 0, resumed.output
        assert ID in resumed.output
        assert len(server.starts) == 1
        assert _tree(tmp_path / "pkg") == server.package


@pytest.mark.parametrize("method", ["publish", "lstat"])
def test_ctrl_c_claiming_directory_resumes_the_accepted_job(tmp_xdg_home, method):
    with ProcessPoolExecutor(
        1, mp_context=multiprocessing.get_context("spawn")
    ) as pool:
        pool.submit(_interrupt_directory_claim, tmp_xdg_home, method).result()


@pytest.mark.parametrize("method", ["publish", "lstat"])
@pytest.mark.parametrize(
    "replacement", [{}, {STATE_FILE: b"foreign"}], ids=["empty", "marker"]
)
def test_ctrl_c_preserves_a_swapped_directory(tmp_xdg_home, method, replacement):
    with ProcessPoolExecutor(
        1, mp_context=multiprocessing.get_context("spawn")
    ) as pool:
        pool.submit(
            _interrupt_directory_claim, tmp_xdg_home, method, replacement
        ).result()


@pytest.mark.parametrize("restart", [False, True], ids=["initial", "after-410"])
@pytest.mark.parametrize(
    "committed", [False, True], ids=["before-replace", "after-replace"]
)
def test_interrupt_saving_accepted_id_follows_that_job_on_retry(
    runner, server, tmp_path, monkeypatch, restart, committed
):
    accepted = ID
    if restart:
        accepted = "11111111-2222-4333-8444-555555555555"
        server.fake.routes.update(
            {
                route.replace(ID, accepted): handler
                for route, handler in server.fake.routes.items()
                if ID in route
            }
        )
        server.fake.routes[f"GET {EXPORTS}/{ID}/files/1"] = (
            410,
            {"detail": "File gone."},
        )
        assert _run(runner, "pkg", "--yes").exit_code == 1

        def replacement(request):
            status, data = server._post(request)
            return status, {**data, "id": accepted}

        server.fake.routes[f"POST {EXPORTS}"] = replacement

    replace = os.replace

    def interrupt_once(source, destination):
        if Path(destination).name == STATE_FILE:
            monkeypatch.setattr(os, "replace", replace)
            if committed:
                replace(source, destination)
            raise KeyboardInterrupt
        return replace(source, destination)

    monkeypatch.setattr(os, "replace", interrupt_once)
    result = _run(runner, "pkg", "--yes")
    assert result.exit_code == 130 and accepted in result.output
    assert server.deleted == 0
    assert len(server.starts) == 1 + restart

    resumed = _run(runner, "pkg", "--yes")
    assert resumed.exit_code == 0, resumed.output
    assert accepted in resumed.output
    assert len(server.starts) == 1 + restart
    assert _tree(tmp_path / "pkg") == server.package
    assert server.deleted == 1


def test_ctrl_c_leaves_the_export_running_and_the_next_run_follows_it(
    runner, server, tmp_path, monkeypatch
):
    def interrupt(_seconds):
        raise KeyboardInterrupt

    monkeypatch.setattr(workspace_export.time, "sleep", interrupt)

    stopped = _run(runner, "pkg", "--yes")

    assert stopped.exit_code == 130
    assert ID in stopped.output and "run the same command again" in stopped.output
    assert server.deleted == 0
    monkeypatch.setattr(workspace_export.time, "sleep", lambda _s: None)

    resumed = _run(runner, "pkg", "--yes")

    assert resumed.exit_code == 0, resumed.output
    assert len(server.starts) == 1


@pytest.mark.parametrize("method", ["publish", "lstat"])
def test_interrupted_claim_refuses_a_swapped_directory(
    runner, server, tmp_path, monkeypatch, method
):
    partial = tmp_path / f"pkg{PARTIAL_SUFFIX}"

    def interrupt(path):
        path.rename(tmp_path / "original")
        path.mkdir()
        raise KeyboardInterrupt

    _after_partial_operation(monkeypatch, method, interrupt)
    previous = signal.getsignal(signal.SIGINT)
    result = _run(runner, "pkg", "--yes")

    assert signal.getsignal(signal.SIGINT) is previous
    assert result.exit_code == 2
    assert partial.is_dir() and not list(partial.iterdir())
    assert len(server.starts) == 1
    assert server.deleted == 0


@pytest.mark.parametrize("swap_directory", [False, True])
def test_interrupted_save_does_not_claim_a_foreign_partial(
    runner, server, tmp_path, monkeypatch, swap_directory
):
    partial = tmp_path / f"pkg{PARTIAL_SUFFIX}"

    def interrupt(path):
        if swap_directory:
            path.rename(tmp_path / "original")
            path.mkdir()
        else:
            (path / STATE_FILE).write_bytes(b"foreign")
        raise KeyboardInterrupt

    _after_partial_operation(monkeypatch, "publish", interrupt)
    result = _run(runner, "pkg", "--yes")

    assert result.exit_code == 2
    assert _tree(partial) == ({} if swap_directory else {STATE_FILE: b"foreign"})
    assert len(server.starts) == 1
    assert server.deleted == 0


@pytest.mark.parametrize("options", [(), ("--zip",)])
def test_another_selection_preserves_the_partial(
    runner, server, tmp_path, monkeypatch, options
):
    def interrupt(_seconds):
        raise KeyboardInterrupt

    monkeypatch.setattr(workspace_export.time, "sleep", interrupt)
    assert _run(runner, "pkg", "--yes").exit_code == 130
    monkeypatch.setattr(workspace_export.time, "sleep", lambda _s: None)

    partial = tmp_path / f"pkg{PARTIAL_SUFFIX}"
    before = _tree(partial)
    result = _run(runner, "pkg", "--yes", "--dataset", DATASET, *options)

    assert result.exit_code == 2
    assert _tree(partial) == before
    assert len(server.starts) == 1


def test_large_selection_keeps_a_small_marker_and_resumes_only_the_same_request(
    runner, server, tmp_path, monkeypatch
):
    ids = [f"00000000-0000-4000-8000-{i:012x}" for i in range(10_000)]
    options = [arg for item in ids for arg in ("--dataset", item)]

    def interrupt(_seconds):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(workspace_export.time, "sleep", interrupt)
        assert _run(runner, "pkg", "--yes", *options).exit_code == 130
    assert server.starts == [{"selection": ids, "include_originals": True}]
    marker = tmp_path / f"pkg{PARTIAL_SUFFIX}" / STATE_FILE
    before = marker.read_bytes()
    assert len(before) < 1024

    server.fake.seen.clear()
    for changed in (options[:-1] + [DATASET], [*options, "--no-originals"]):
        assert _run(runner, "pkg", "--yes", *changed).exit_code == 2
        assert marker.read_bytes() == before
    assert server.fake.seen == []

    options[-1] = ids[-1].upper()
    resumed = _run(runner, "pkg", "--yes", *options)
    assert resumed.exit_code == 0, resumed.output
    assert len(server.starts) == 1
    assert _tree(tmp_path / "pkg") == server.package


def test_an_existing_output_is_refused(runner, server, tmp_path):
    (tmp_path / "pkg").mkdir()

    assert _run(runner, "pkg", "--yes").exit_code == 2
    assert server.fake.seen == []


def test_a_bad_id_is_refused(runner, server):
    assert _run(runner, "pkg", "--yes", "--map", "not-an-id").exit_code == 2
    assert server.fake.seen == []


class _Broken(httpx.SyncByteStream):
    """The first ``cut`` bytes of ``data``, then a dropped connection."""

    def __init__(self, data: bytes, cut: int):
        self.data, self.cut = data, cut

    def __iter__(self):
        yield self.data[: self.cut]
        raise httpx.ReadError("connection reset")


@pytest.mark.parametrize("options", [(), ("--zip",)])
@pytest.mark.parametrize("missing", ["O_NOFOLLOW", "fchmod"])
def test_a_connection_lost_mid_file_exits_4_and_the_next_run_resumes(
    runner, server, tmp_path, monkeypatch, options, missing
):
    monkeypatch.delattr(os, missing, raising=False)
    position = list(server.package).index(f"files/{_sha(RASTER)}")
    etag = f'"{_sha(RASTER)}"'

    def broken(_request):
        return httpx.Response(200, stream=_Broken(RASTER, 50), headers={"etag": etag})

    route = f"GET {EXPORTS}/{ID}/files/{position}"
    working = server.fake.routes[route]
    server.fake.routes[route] = raw(broken)

    lost = _run(runner, "pkg", "--yes", *options)

    assert lost.exit_code == 4, lost.output
    assert "Network error: ReadError" in lost.output and ID in lost.output
    server.fake.routes[route] = working
    server.ranges.clear()

    resumed = _run(runner, "pkg", "--yes", *options)

    assert resumed.exit_code == 0, resumed.output
    if options:
        with zipfile.ZipFile(tmp_path / "pkg") as archive:
            assert archive.read(f"files/{_sha(RASTER)}") == RASTER
    else:
        assert (tmp_path / "pkg" / f"files/{_sha(RASTER)}").read_bytes() == RASTER
    assert len(server.starts) == 1
    assert "bytes=50-" in server.ranges


def test_ctrl_c_while_starting_says_the_export_may_have_started(runner, server):
    def interrupted(_request):
        raise KeyboardInterrupt

    server.fake.routes[f"POST {EXPORTS}"] = interrupted

    result = _run(runner, "pkg", "--yes")

    assert result.exit_code == 130
    assert "next run names it as already running" in result.output


def _interrupt_directory_publication(tmp_path):
    def host_profile(*args, **kwargs):
        pytest.fail("spawned export consulted the host profile resolver")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(config, "user_config_dir", host_profile)
        server = _mock_server(patch, tmp_path)
        rename = workspace_export._rename_new

        def interrupt(source, destination):
            rename(source, destination)
            if destination.name == "pkg":
                signal.raise_signal(signal.SIGINT)

        patch.setattr(workspace_export, "_rename_new", interrupt)
        signal.signal(signal.SIGINT, signal.default_int_handler)
        result = _run(CliRunner(), "pkg", "--yes")

        assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
        assert result.exit_code == 130, result.output
        assert f"Interrupted while finishing export {ID}" in result.output
        assert server.deleted == 0
        assert _tree(tmp_path / "pkg") == server.package
        assert not (tmp_path / f"pkg{PARTIAL_SUFFIX}").exists()


def test_ctrl_c_at_publication_leaves_only_package_files(tmp_xdg_home):
    with ProcessPoolExecutor(
        1, mp_context=multiprocessing.get_context("spawn")
    ) as pool:
        pool.submit(_interrupt_directory_publication, tmp_xdg_home).result()


def test_ctrl_c_while_finishing_says_the_package_is_complete(runner, server, tmp_path):
    def interrupted(_request):
        raise KeyboardInterrupt

    server.fake.routes[f"DELETE {EXPORTS}/{ID}"] = interrupted

    result = _run(runner, "pkg", "--yes")

    assert result.exit_code == 130
    assert f"Interrupted while finishing export {ID}" in result.output
    assert _tree(tmp_path / "pkg") == server.package


@pytest.mark.parametrize("options", [(), ("--zip",)])
@pytest.mark.parametrize("marker", [None, "{", "[]", "matching"])
def test_unknown_partial_contents_are_never_claimed(
    runner, server, tmp_path, options, marker
):
    partial = tmp_path / f"pkg{PARTIAL_SUFFIX}"
    nested = partial / "objects"
    nested.mkdir(parents=True)
    (nested / "notes").write_bytes(b"personal notes")
    (partial / "report.json").write_bytes(b"unrelated")
    if marker == "matching":
        marker = json.dumps(
            {
                "export_id": ID,
                "instance": GEOLENS_INSTANCE,
                "request": {"selection": None, "include_originals": True},
            }
        )
    if marker is not None:
        (partial / STATE_FILE).write_text(marker)
    before = _tree(partial)
    modes = _mode(partial), _mode(nested)

    result = _run(runner, "pkg", "--yes", *options)

    assert result.exit_code == 2 and "pkg.partial" in result.output
    assert _tree(partial) == before
    assert (_mode(partial), _mode(nested)) == modes
    assert server.fake.seen == []


@pytest.mark.parametrize("status", [200, 410])
def test_resume_refuses_a_replaced_marker_even_if_the_id_matches(
    runner, server, tmp_path, status
):
    marker = tmp_path / f"pkg{PARTIAL_SUFFIX}" / STATE_FILE
    original = tmp_path / "original"
    route = f"GET {EXPORTS}/{ID}"
    server.fake.routes[route] = (500, {"detail": "Unavailable."})
    assert _run(runner, "pkg", "--yes").exit_code == 5

    def restore(request):
        marker.rename(original)
        marker.write_bytes(original.read_bytes())
        return (410, {}) if status == 410 else server._state(request)

    server.fake.routes[route] = restore
    result = _run(runner, "pkg", "--yes")

    assert result.exit_code == 2 and server.deleted == 0
    assert marker.read_bytes() == original.read_bytes()
    assert len(server.starts) == 1
    assert not (tmp_path / "pkg").exists()


@pytest.mark.parametrize("position", [3, 2], ids=["manifest", "last-file"])
@pytest.mark.parametrize("status", [200, 410])
@pytest.mark.parametrize("swap", ["directory", "marker", "in-place"])
def test_replaced_partial_during_download_preserves_both_exports(
    runner, server, tmp_path, position, status, swap
):
    partial = tmp_path / f"pkg{PARTIAL_SUFFIX}"
    marker = partial / STATE_FILE
    original = tmp_path / "original"
    route = f"GET {EXPORTS}/{ID}/files/{position}"
    download = server.fake.routes[route]
    if swap != "directory":
        server.fake.routes[route] = (500, {"detail": "Unavailable."})
        assert _run(runner, "pkg", "--yes").exit_code == 5
    before = {}

    @raw
    def replace(request):
        other = marker.read_bytes().replace(ID.encode(), DATASET.encode())
        if swap == "directory":
            partial.rename(original)
            partial.mkdir()
        elif swap == "marker":
            marker.rename(original)
        else:
            original.write_bytes(marker.read_bytes())
        marker.write_bytes(other)
        before.update(_tree(partial))
        return httpx.Response(410) if status == 410 else download(request)

    server.fake.routes[route] = replace
    options = ("--zip",) if swap == "marker" else ()
    result = _run(runner, "pkg", "--yes", *options)

    assert result.exit_code == 2 and "pkg.partial" in result.output
    assert not (tmp_path / "pkg").exists() and server.deleted == 0
    assert _tree(partial) == before
    if swap == "directory":
        partial.rename(tmp_path / "other")
        original.rename(partial)
    else:
        original.replace(marker)
    assert json.loads(marker.read_bytes())["export_id"] == ID
    server.fake.routes[route] = download
    retry = _run(runner, "pkg", "--yes", *options)
    assert retry.exit_code == 0, retry.output
    assert len(server.starts) == 1 and server.deleted == 1


@pytest.mark.parametrize(
    ("options", "interrupt"), [((), False), (("--zip",), False), (("--zip",), True)]
)
def test_restored_directory_during_verification_is_not_published(
    runner, server, tmp_path, monkeypatch, options, interrupt
):
    partial = tmp_path / f"pkg{PARTIAL_SUFFIX}"
    moved = tmp_path / "moved"
    verify = workspace_export._verify

    def restore_after_read(root, entry, copy=None):
        info = verify(root, entry, copy)
        if entry.path == "workspace.json":
            partial.rename(moved)
            partial.mkdir()
            (moved / STATE_FILE).rename(partial / STATE_FILE)
            if interrupt:
                raise KeyboardInterrupt
        return info

    with monkeypatch.context() as patch:
        patch.setattr(workspace_export, "_verify", restore_after_read)
        result = _run(runner, "pkg", "--yes", *options)

    assert result.exit_code == (130 if interrupt else 2)
    assert server.deleted == 0
    assert not (tmp_path / "pkg").exists()
    assert json.loads((partial / STATE_FILE).read_bytes())["export_id"] == ID
    (partial / STATE_FILE).rename(moved / STATE_FILE)
    partial.rmdir()
    moved.rename(partial)
    retry = _run(runner, "pkg", "--yes", *options)
    assert retry.exit_code == 0, retry.output
    assert len(server.starts) == 1


@pytest.mark.parametrize("options", [(), ("--zip",)])
@pytest.mark.parametrize("change", ["missing", "replaced", "edited", "extra"])
def test_changed_members_during_final_verification_preserve_the_partial(
    runner, server, tmp_path, monkeypatch, options, change
):
    partial = tmp_path / f"pkg{PARTIAL_SUFFIX}"
    raster = partial / f"files/{_sha(RASTER)}"
    notes = raster.parent / "notes"
    before = {}
    hash_prefix = workspace_export._hash_prefix

    def restore(path, digest, copy=None):
        result = hash_prefix(path, digest, copy)
        if path.name == "workspace.json":
            if change == "missing":
                raster.unlink()
            elif change == "replaced":
                # Replace the very file just read, before its caller can stat it.
                original = path.rename(tmp_path / "original")
                path.write_bytes(original.read_bytes())
            elif change == "edited":
                raster.write_bytes(b"X" * len(RASTER))
                os.utime(raster, (100, 100))
            else:
                notes.write_bytes(b"personal notes")
            before.update(_tree(partial))
        return result

    with monkeypatch.context() as patch:
        patch.setattr(workspace_export, "_hash_prefix", restore)
        result = _run(runner, "pkg", "--yes", *options)

    assert result.exit_code == 2 and "pkg.partial" in result.output
    assert server.deleted == 0
    assert not (tmp_path / "pkg").exists()
    assert _tree(partial) == before
    if change == "extra":
        notes.rename(tmp_path / "notes")
    retry = _run(runner, "pkg", "--yes", *options)
    assert retry.exit_code == 0, retry.output
    assert len(server.starts) == 1 and server.deleted == 1
    if not options:
        assert _tree(tmp_path / "pkg") == server.package


@pytest.mark.parametrize("options", [(), ("--zip",)])
def test_output_created_during_download_is_preserved(runner, server, tmp_path, options):
    output = tmp_path / "pkg"

    @raw
    def last(request):
        if options:
            output.write_bytes(b"someone else's file")
        else:
            output.mkdir()
        return server._file(2, request)

    server.fake.routes[f"GET {EXPORTS}/{ID}/files/2"] = last

    result = _run(runner, "pkg", "--yes", *options)

    assert result.exit_code == 2
    if options:
        assert output.read_bytes() == b"someone else's file"
    else:
        assert list(output.iterdir()) == []
    assert (tmp_path / f"pkg{PARTIAL_SUFFIX}" / STATE_FILE).is_file()
    assert server.deleted == 0


def test_directory_created_at_publication_is_not_replaced(
    runner, server, tmp_path, monkeypatch
):
    output = tmp_path / "pkg"
    marker = tmp_path / f"pkg{PARTIAL_SUFFIX}" / STATE_FILE
    unused = workspace_export._require_unused

    def create_after_check(path):
        unused(path)
        if marker.exists():
            output.mkdir()

    monkeypatch.setattr(workspace_export, "_require_unused", create_after_check)
    result = _run(runner, "pkg", "--yes")

    assert result.exit_code == 2 and server.deleted == 0
    assert list(output.iterdir()) == []
    assert marker.is_file()


@pytest.mark.parametrize("options", [(), ("--zip",)])
def test_changed_bytes_before_publication_keep_server_copy(
    runner, server, tmp_path, options
):
    partial = tmp_path / f"pkg{PARTIAL_SUFFIX}"

    @raw
    def last(request):
        raster = partial / f"files/{_sha(RASTER)}"
        raster.write_bytes(b"X" * len(RASTER))
        return server._file(2, request)

    server.fake.routes[f"GET {EXPORTS}/{ID}/files/2"] = last

    result = _run(runner, "pkg", "--yes", *options)

    assert result.exit_code == 1 and "doesn't match" in result.output
    assert not (tmp_path / "pkg").exists()
    assert (partial / STATE_FILE).is_file()
    assert server.deleted == 0


def test_second_process_cannot_resume_while_range_in_flight(runner, server, tmp_path):
    server.served[1] = RASTER[:100]
    assert _run(runner, "pkg", "--yes").exit_code == 1
    server.served[1] = RASTER
    other = []

    @raw
    def resume(request):
        assert request.headers["range"] == "bytes=100-"
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                """
import sys
from pathlib import Path
from types import SimpleNamespace
from geolens_cli.workspace_export import Request, Stop, run_export
try:
    run_export(sdk=lambda: sys.exit(99), instance=sys.argv[1], out=None,
               output=Path(sys.argv[2]), request=Request(None, True),
               zip_output=False, keep_on_server=False, yes=True)
except Stop as exc:
    sys.exit(exc.code if "lock" in str(exc) else 98)
""",
                GEOLENS_INSTANCE,
                str(tmp_path / "pkg"),
            ],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            timeout=20,
        )
        other.append(result.returncode)
        return server._file(1, request)

    server.fake.routes[f"GET {EXPORTS}/{ID}/files/1"] = resume

    resumed = _run(runner, "pkg", "--yes")

    assert other == [2]
    assert resumed.exit_code == 0, resumed.output
    assert _tree(tmp_path / "pkg") == server.package
    assert server.deleted == 1


@pytest.mark.parametrize(
    "args",
    [
        ("workspace", "export", "pkg", "--yes"),
        ("--json", "workspace", "export", "pkg", "--yes"),
        ("workspace", "export", "pkg", "--yes", "--json"),
    ],
    ids=["human", "global-json", "local-json"],
)
def test_cleanup_timeout_reports_verified_package(runner, server, tmp_path, args):
    def timeout(_request):
        raise httpx.ReadTimeout("timeout")

    server.fake.routes[f"DELETE {EXPORTS}/{ID}"] = timeout
    result = runner.invoke(main.app, args)

    assert result.exit_code == 0, result.output
    assert _tree(tmp_path / "pkg") == server.package
    if "--json" in args:
        assert result.stderr == ""
        data = json.loads(result.stdout)
        assert data["exit_code"] == 0
        assert data["deleted_on_server"] is False
    else:
        assert "every checksum verified" in result.output
        assert "confirm" in result.output


def test_interrupted_zip_resumes_without_new_approval(
    runner, server, tmp_path, monkeypatch
):
    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(zipfile.ZipFile, "open", interrupt)
        result = _run(runner, "pkg.zip", "--yes", "--zip")

    assert result.exit_code == 130
    assert not (tmp_path / "pkg.zip").exists()
    assert server.deleted == 0
    assert (tmp_path / f"pkg.zip{PARTIAL_SUFFIX}" / STATE_FILE).is_file()
    retry = _run(runner, "pkg.zip", "--yes", "--zip")
    assert retry.exit_code == 0, retry.output
    assert len(server.starts) == 1
    with zipfile.ZipFile(tmp_path / "pkg.zip") as archive:
        assert archive.namelist() == list(server.package)


@pytest.mark.parametrize("options", [(), ("--yes",)])
def test_unknown_selection_names_ids_with_or_without_confirmation(
    runner, server, options
):
    server.fake.routes[f"POST {EXPORTS}"] = (
        422,
        {"detail": {"code": "workspace_selection_unknown", "ids": [DATASET]}},
    )
    result = _run(runner, "pkg", "--dataset", DATASET, *options)
    assert result.exit_code == 2
    assert DATASET in result.output


def test_partial_created_during_start_is_never_claimed(runner, server, tmp_path):
    partial = tmp_path / f"pkg{PARTIAL_SUFFIX}"

    def start(request):
        partial.mkdir()
        (partial / STATE_FILE).write_bytes(b"unrelated")
        return server._post(request)

    server.fake.routes[f"POST {EXPORTS}"] = start
    result = _run(runner, "pkg", "--yes")

    assert result.exit_code == 2
    assert _tree(partial) == {STATE_FILE: b"unrelated"}
    assert server.deleted == 0


@pytest.mark.parametrize(
    "replacement", [{}, {STATE_FILE: b"foreign"}], ids=["empty", "marker"]
)
def test_concurrent_partial_creation_wins_the_claim(
    runner, server, tmp_path, monkeypatch, replacement
):
    partial = tmp_path / f"pkg{PARTIAL_SUFFIX}"
    publish = workspace_export._rename_new

    def create_first(source, destination):
        if destination.name == partial.name:
            destination.mkdir()
            for name, contents in replacement.items():
                (destination / name).write_bytes(contents)
        publish(source, destination)

    monkeypatch.setattr(workspace_export, "_rename_new", create_first)
    result = _run(runner, "pkg", "--yes")

    assert result.exit_code == 2, result.output
    assert partial.is_dir() and _tree(partial) == replacement
    assert len(server.starts) == 1
    assert server.deleted == 0


def test_rate_limited_resume_does_not_start_a_second_job(runner, server):
    server.served[1] = RASTER[:100]
    assert _run(runner, "pkg", "--yes").exit_code == 1
    server.fake.routes[f"GET {EXPORTS}/{ID}"] = (429, {"detail": "Try later."})

    result = _run(runner, "pkg", "--yes")

    assert result.exit_code == 1 and "Try later." in result.output
    assert len(server.starts) == 1


@pytest.mark.parametrize("hardlink", [False, True])
def test_resuming_refuses_links_even_without_posix_flags(
    runner, server, tmp_path, monkeypatch, hardlink
):
    server.served[1] = RASTER[:100]
    assert _run(runner, "pkg", "--yes").exit_code == 1
    partial = tmp_path / f"pkg{PARTIAL_SUFFIX}"
    raster = partial / f"files/{_sha(RASTER)}"
    outside = tmp_path / "original"
    raster.rename(outside)
    if hardlink:
        raster.hardlink_to(outside)
    else:
        raster.symlink_to(outside)
    server.served[1] = RASTER
    server.fake.seen.clear()
    monkeypatch.delattr(os, "O_NOFOLLOW", raising=False)

    result = _run(runner, "pkg", "--yes")

    assert result.exit_code == 2 and "pkg.partial" in result.output
    assert outside.read_bytes() == RASTER[:100]
    assert server.fake.seen == []


def test_retry_after_410_replaces_changed_prefix_and_drops_only_stale_members(
    runner, server, tmp_path
):
    route = f"GET {EXPORTS}/{ID}/files/2"
    original = server.fake.routes[route]
    server.fake.routes[route] = (410, {"detail": "Expired."})
    assert _run(runner, "pkg", "--yes").exit_code == 1
    server.fake.routes[route] = original
    partial = tmp_path / f"pkg{PARTIAL_SUFFIX}"
    dataset = f"objects/datasets/{DATASET}.json"
    (partial / dataset).write_bytes(b"old")
    updated = _package({dataset: b'{"id": "updated"}'})
    previous = f"files/{_sha(RASTER)}"
    next_path = f"files/{_sha(b'new')}"
    manifest = json.loads(updated["workspace.json"])
    manifest["files"][1].update(path=next_path, size=3, sha256=_sha(b"new"))
    server.package = {
        dataset: updated[dataset],
        next_path: b"new",
        "report.json": updated["report.json"],
        "workspace.json": json.dumps(manifest).encode(),
    }
    server.served = list(server.package.values())
    server.ranges.clear()

    result = _run(runner, "pkg", "--yes")

    assert result.exit_code == 0, result.output
    assert len(server.starts) == 2
    assert server.ranges == [None] * 4
    assert not (tmp_path / "pkg" / previous).exists()
    assert _tree(tmp_path / "pkg") == server.package


@pytest.mark.parametrize("when", ["worker", "manifest", "restart", "publication"])
def test_foreign_manifest_is_preserved(runner, server, tmp_path, monkeypatch, when):
    partial = tmp_path / f"pkg{PARTIAL_SUFFIX}"
    manifest = partial / "workspace.json"
    foreign = server.package["workspace.json"] + b"\n"

    if when in ("worker", "restart"):
        if when == "restart":
            server.fake.routes[f"GET {EXPORTS}/{ID}/files/1"] = (
                410,
                {"detail": "Gone"},
            )
            assert _run(runner, "pkg", "--yes").exit_code == 1
            server = Server(server.fake)
        route = f"POST {EXPORTS}" if when == "restart" else f"GET {EXPORTS}/{ID}"
        original = server.fake.routes[route]

        def restore(request):
            manifest.write_bytes(foreign)
            return original(request)

        server.fake.routes[route] = restore
    elif when == "manifest":
        server.served[1] = RASTER[:100]
        assert _run(runner, "pkg", "--yes").exit_code == 1
        server.served[1] = RASTER

        @raw
        def edit(request):
            manifest.write_bytes(foreign)
            return server._file(3, request)

        server.fake.routes[f"GET {EXPORTS}/{ID}/files/3"] = edit
    else:
        write = workspace_export.write_private

        def concurrent_write(path, data):
            if data == server.package["workspace.json"]:
                manifest.write_bytes(foreign)
            write(path, data)

        monkeypatch.setattr(workspace_export, "write_private", concurrent_write)

    result = _run(runner, "pkg", "--yes")

    assert result.exit_code == 2 and server.deleted == 0
    assert manifest.read_bytes() == foreign
    assert (partial / STATE_FILE).is_file()
    assert not (tmp_path / "pkg").exists()


@pytest.mark.parametrize("when", ["resuming", "earlier-download", "range", "full"])
def test_foreign_member_is_preserved(runner, server, tmp_path, when):
    partial = tmp_path / f"pkg{PARTIAL_SUFFIX}"
    raster = partial / f"files/{_sha(RASTER)}"
    foreign = b"x" * 100
    if when != "earlier-download":
        server.served[1] = RASTER[:100]
        assert _run(runner, "pkg", "--yes").exit_code == 1
        server.served[1] = RASTER

    @raw
    def edit(request):
        raster.parent.mkdir(exist_ok=True)
        raster.write_bytes(foreign)
        os.utime(raster, (100, 100))
        if when == "full":
            request.headers.pop("range")
        return server._file(position, request)

    position = {"resuming": 3, "earlier-download": 0, "range": 1, "full": 1}[when]
    server.fake.routes[f"GET {EXPORTS}/{ID}/files/{position}"] = edit

    result = _run(runner, "pkg", "--yes")

    assert result.exit_code == 2 and server.deleted == 0
    assert raster.read_bytes() == foreign
    assert (partial / STATE_FILE).is_file()
    assert not (tmp_path / "pkg").exists()


@pytest.mark.parametrize("restart", [False, True], ids=["zip", "expired"])
def test_foreign_replacement_during_cleanup_is_preserved(
    runner, server, tmp_path, monkeypatch, restart
):
    partial = tmp_path / f"pkg{PARTIAL_SUFFIX}"
    dataset, raster = list(server.package)[:2]
    if restart:
        server.fake.routes[f"GET {EXPORTS}/{ID}/files/2"] = (410, {"detail": "Gone"})
        assert _run(runner, "pkg", "--yes").exit_code == 1
        server = Server(server.fake, _package({dataset: b"new", raster: b"updated"}))

    unlink = Path.unlink

    def restore_after_first(path, *args, **kwargs):
        unlink(path, *args, **kwargs)
        if path.absolute() == partial / dataset:
            (partial / raster).rename(tmp_path / "original")
            (partial / raster).write_bytes(b"personal notes")

    monkeypatch.setattr(Path, "unlink", restore_after_first)
    options = () if restart else ("--zip",)
    result = _run(runner, "pkg", "--yes", *options)

    assert (tmp_path / "original").read_bytes() == RASTER
    assert (partial / raster).read_bytes() == b"personal notes"
    assert result.exit_code == 2 and server.deleted == 0
    assert (partial / STATE_FILE).is_file()
    if restart:
        assert not (tmp_path / "pkg").exists()
    else:
        with zipfile.ZipFile(tmp_path / "pkg") as archive:
            assert archive.read(raster) == RASTER
