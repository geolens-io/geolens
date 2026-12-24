"""`geolens arcgis migrate`: the export bundle for items GeoLens can't host."""

from __future__ import annotations

import hashlib
import json
import secrets
import shutil
import stat
from pathlib import Path

import httpx
import pytest

from geolens_cli import arcgis_migrate as migrate
from geolens_cli import arcgis_migrate_export as export_module
from geolens_cli import arcgis_plan as plan_module
from geolens_cli.arcgis_migrate_state import ItemState, MigrationState
from geolens_cli.arcgis_portal import redact_json

from . import test_arcgis_migrate_layers as layers
from .arcgis_fake import C1, C2, C3, D1, D2, NO_FILE_PAGE, FakePortal, portal_routes
from .test_arcgis_migrate_layers import _migrate, _state, _write_plan

geolens = layers.geolens
quick = layers.quick

STORY_FIXTURE = Path(__file__).parent / "fixtures" / "arcgis_story"
TOKEN = secrets.token_urlsafe(16)
WEB_MAP = "b1b1b1b1b1b1b1b1b1b1b1b1b1b1b1b1"


def _resources(*names: str) -> dict:
    return {
        "total": len(names),
        "start": 1,
        "num": len(names),
        "nextStart": -1,
        "resources": [{"resource": n, "size": 3} for n in names],
    }


def _routes(overrides: dict | None = None) -> dict:
    return portal_routes(overrides)


@pytest.fixture
def install(monkeypatch):
    def install(overrides: dict | None = None) -> FakePortal:
        portal = FakePortal(_routes(overrides))
        monkeypatch.setattr(migrate, "build_opener", lambda: portal)
        return portal

    return install


def _plan(tmp_path: Path, rows: dict | None = None) -> Path:
    """A plan whose export items depend on nothing, so they run alone."""
    path = _write_plan(tmp_path, rows=rows)
    plan = json.loads(path.read_text())
    for item in plan["items"]:
        if item["action"] == "export_only":
            item["depends_on"] = []
    path.write_text(json.dumps(plan))
    return path


def _export(plan_file: Path, *parts: str) -> Path:
    return plan_file.parent.joinpath("export", *parts)


def test_the_index_is_written_when_the_export_folder_is_gone(tmp_path):
    from types import SimpleNamespace

    from geolens_cli import arcgis_migrate_export as export
    from geolens_cli.arcgis_portal import Redactor

    item = {
        "id": C3,
        "title": "Parcel dashboard",
        "type": "Dashboard",
        "owner": "o",
        "action": "export_only",
    }
    record = {"bytes": 1024, "partial": False, "errors": [], "path": "export/d"}
    state = SimpleNamespace(items={C3: SimpleNamespace(export=record, status="done")})
    folder = tmp_path / "run" / "export"
    ctx = SimpleNamespace(export_dir=folder, redact=Redactor(), inventory={})

    export.write_index(ctx, {"items": [item]}, state)

    assert "Parcel dashboard" in (folder / "INDEX.md").read_text()
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700


def test_a_dashboard_is_saved_with_its_data_and_resources(
    runner, tmp_path, geolens, install
):
    token = secrets.token_urlsafe(16)
    portal = install(
        {
            f"content/items/{C3}/resources": _resources("logo.png", "notes/info.json"),
            f"content/items/{C3}/resources/logo.png": b"PNG",
            f"content/items/{C3}/resources/notes/info.json": {"apiKey": "k", "ok": 1},
        }
    )
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", C3, "--token", token)

    assert result.exit_code == 0, result.output
    folder = _export(plan_file, "dashboard", C3)
    assert set(json.loads((folder / "item.json").read_text())) == {"inventory", "item"}
    assert json.loads((folder / "data.json").read_text())
    assert (folder / "resources" / "logo.png").read_bytes() == b"PNG"
    info = json.loads((folder / "resources" / "notes" / "info.json").read_text())
    assert info == {"apiKey": "[REDACTED]", "ok": 1}
    index = _export(plan_file, "INDEX.md").read_text()
    assert "Parcel dashboard" in index and "Maps carry over" in index
    entry = _state(plan_file)["items"][C3]
    assert entry["status"] == "done" and entry["export"]["partial"] is False
    assert entry["owner_id"] is None
    assert {r.headers.get("x-esri-authorization") for r in portal.seen} == {
        f"Bearer {token}"
    }


def test_every_exported_file_and_folder_is_private_and_holds_no_credential(
    runner, tmp_path, geolens, install
):
    token = secrets.token_urlsafe(16)
    install(
        {
            f"content/items/{C3}/data": {"title": "x", "note": f"token={token}"},
            f"content/items/{C3}/resources": _resources("logo.png", "deep/a.bin"),
            f"content/items/{C3}/resources/logo.png": b"PNG",
            f"content/items/{C3}/resources/deep/a.bin": b"BIN",
        }
    )
    plan_file = _plan(tmp_path, rows={C3: {"type": "Form"}})

    result, _ = _migrate(runner, plan_file, "--only", C3, "--token", token)

    assert result.exit_code == 0, result.output
    entries = list(_export(plan_file).rglob("*"))
    files = [p for p in entries if p.is_file()]
    assert {p.name for p in files} >= {"logo.png", "a.bin", "item.json", "INDEX.md"}
    for path in entries:
        mode = stat.S_IMODE(path.stat().st_mode)
        assert mode == (0o600 if path.is_file() else 0o700), path
    for path in files:
        assert token.encode() not in path.read_bytes()


def test_an_item_without_data_saves_only_its_json_and_no_error(
    runner, tmp_path, geolens, install
):
    portal = install(
        {
            f"content/items/{D1}/data": (400, {"error": {"code": 400}}),
            f"content/items/{D1}/resources": _resources(),
        }
    )
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", D1, "--token", TOKEN)

    assert result.exit_code == 0, result.output
    folder = _export(plan_file, "image-service", D1)
    assert sorted(p.name for p in folder.iterdir()) == ["item.json"]
    assert portal.requests_to(f"content/items/{D1}/data")
    assert _state(plan_file)["items"][D1]["export"]["errors"] == []


def test_a_service_type_that_stores_data_is_saved(runner, tmp_path, geolens, install):
    install({f"content/items/{D1}/data": b"<kml>uploaded</kml>"})
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", D1, "--token", TOKEN)

    assert result.exit_code == 0, result.output
    folder = _export(plan_file, "image-service", D1)
    assert (folder / "data.bin").read_bytes() == b"<kml>uploaded</kml>"


def test_a_storymap_gets_story_text_images_and_map_links(
    runner, tmp_path, geolens, install
):
    data = json.loads((STORY_FIXTURE / "storymap_data.json").read_text())
    install(
        {
            f"content/items/{C2}/data": data,
            f"content/items/{C2}/resources": _resources("cover photo.jpg"),
            f"content/items/{C2}/resources/cover%20photo.jpg": b"JPG",
        }
    )
    plan_file = _plan(tmp_path, rows={C2: {"type": "StoryMap"}})

    result, _ = _migrate(runner, plan_file, "--only", C2)

    assert result.exit_code == 0, result.output
    folder = _export(plan_file, "storymap", C2)
    text = (folder / "story.md").read_text()
    assert text.startswith("# Open Space Theme")
    assert "![Preserve, 2025](resources/cover%20photo.jpg)" in text
    # The web map wasn't migrated, so the link points at the ArcGIS item.
    assert f"/home/item.html?id={WEB_MAP}" in text
    assert (folder / "resources" / "cover photo.jpg").read_bytes() == b"JPG"
    assert _state(plan_file)["items"][C2]["export"]["story"] is True


_TILE_CONFIG = "GET /settings/tile-config/"


def _lost_on_the_network(seen):
    raise httpx.ReadTimeout("slow")


@pytest.mark.parametrize(
    ("reply", "origin"),
    [
        ({"public_app_url": "https://maps.example.org/"}, "https://maps.example.org"),
        ({"public_app_url": None}, "https://geolens.example.org"),
        (
            (500, {"detail": "boom", "status": 500, "title": "Error"}),
            "https://geolens.example.org",
        ),
        (_lost_on_the_network, "https://geolens.example.org"),
    ],
)
def test_a_story_links_to_the_geolens_map_made_from_its_web_map(
    runner, tmp_path, geolens, install, reply, origin
):
    geolens.routes[_TILE_CONFIG] = reply
    data = json.loads((STORY_FIXTURE / "storymap_data.json").read_text())
    install({f"content/items/{C2}/data": data})
    plan_file = _plan(tmp_path, rows={C2: {"type": "StoryMap"}})
    state = plan_file.parent / "arcgis-migration-state.json"
    state.write_text(
        json.dumps(
            {
                "schema_version": "1",
                "portal_url": json.loads(plan_file.read_text())["portal"]["url"],
                "geolens_instance": layers.GEOLENS_INSTANCE,
                "items": {WEB_MAP: {"status": "done", "map_id": "m-123"}},
            }
        )
    )

    result, _ = _migrate(runner, plan_file, "--only", C2)

    assert result.exit_code == 0, result.output
    text = (_export(plan_file, "storymap", C2) / "story.md").read_text()
    assert f"({origin}/maps/m-123)" in text
    # Read once, when the story first links to a GeoLens map.
    reads = [s for s in geolens.seen if s.url.endswith("/settings/tile-config/")]
    assert len(reads) == 1


def test_a_lookup_lost_on_the_network_is_asked_again_for_the_next_story():
    from types import SimpleNamespace

    import typer

    from geolens_cli import arcgis_migrate_export as export
    from geolens_cli._sdk_helpers import EXIT_NETWORK
    from geolens_cli.arcgis_migrate_session import MigrationContext

    replies: list[object] = [
        typer.Exit(EXIT_NETWORK),
        SimpleNamespace(public_app_url="https://maps.example.org"),
    ]

    class GeoLens:
        def call(self, fn):
            reply = replies.pop(0)
            if isinstance(reply, BaseException):
                raise reply
            return reply

    ctx = MigrationContext(
        geolens=GeoLens(),
        inventory={},
        portal=None,
        save=lambda: None,
        items={"a": SimpleNamespace(map_id="m-1"), "b": SimpleNamespace(map_id="m-2")},
        web_origin="https://geolens.example.org",
    )

    assert [export._map_link(ctx, i) for i in ("a", "b")] == [
        "https://geolens.example.org/maps/m-1",
        "https://maps.example.org/maps/m-2",
    ]


def test_a_story_asks_for_the_app_url_once_even_when_it_is_lost():
    from types import SimpleNamespace

    import typer

    from geolens_cli import arcgis_migrate_export as export
    from geolens_cli._sdk_helpers import EXIT_NETWORK
    from geolens_cli.arcgis_migrate_session import MigrationContext

    calls: list[object] = []

    class GeoLens:
        def call(self, fn):
            calls.append(fn)
            raise typer.Exit(EXIT_NETWORK)

    ctx = MigrationContext(
        geolens=GeoLens(),
        inventory={},
        portal=None,
        save=lambda: None,
        items={"a": SimpleNamespace(map_id="m-1"), "b": SimpleNamespace(map_id="m-2")},
        web_origin="https://geolens.example.org",
    )

    link = export._story_links(ctx)
    assert [link(i) for i in ("a", "b", "a")] == [
        "https://geolens.example.org/maps/m-1",
        "https://geolens.example.org/maps/m-2",
        "https://geolens.example.org/maps/m-1",
    ]
    assert len(calls) == 1
    export._story_links(ctx)("a")
    assert len(calls) == 2


def test_the_web_app_url_is_read_once_for_every_story_link():
    from types import SimpleNamespace

    from geolens_cli import arcgis_migrate_export as export
    from geolens_cli.arcgis_migrate_session import MigrationContext

    calls: list[object] = []

    class GeoLens:
        def call(self, fn):
            calls.append(fn)
            return SimpleNamespace(public_app_url="https://maps.example.org")

    ctx = MigrationContext(
        geolens=GeoLens(),
        inventory={},
        portal=None,
        save=lambda: None,
        items={"a": SimpleNamespace(map_id="m-1"), "b": SimpleNamespace(map_id="m-2")},
        web_origin="https://geolens.example.org",
    )

    assert [export._map_link(ctx, i) for i in ("a", "b")] == [
        "https://maps.example.org/maps/m-1",
        "https://maps.example.org/maps/m-2",
    ]
    assert len(calls) == 1


def test_the_size_cap_stops_the_download_and_marks_the_item_partial(
    runner, tmp_path, geolens, install
):
    install(
        {
            f"content/items/{C3}/resources": _resources("a.bin", "b.bin"),
            f"content/items/{C3}/resources/a.bin": b"x" * 600_000,
            f"content/items/{C3}/resources/b.bin": b"y" * 600_000,
        }
    )
    plan_file = _plan(tmp_path)

    result, _ = _migrate(
        runner, plan_file, "--only", C3, "--token", TOKEN, "--export-cap-mb", "1"
    )

    assert result.exit_code == 0, result.output
    folder = _export(plan_file, "dashboard", C3) / "resources"
    assert (folder / "a.bin").exists() and not (folder / "b.bin").exists()
    entry = _state(plan_file)["items"][C3]
    assert entry["export"]["partial"] is True
    assert "partial" in entry["notes"][1]
    assert "| partial |" in _export(plan_file, "INDEX.md").read_text()


def test_a_refused_resource_list_is_recorded_and_the_item_still_completes(
    runner, tmp_path, geolens, install
):
    install({f"content/items/{C3}/resources": (403, {"error": {"code": 403}})})
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", C3, "--token", TOKEN)

    assert result.exit_code == 0, result.output
    entry = _state(plan_file)["items"][C3]
    assert entry["status"] == "done"
    assert any("resources" in e for e in entry["export"]["errors"])
    assert "complete, with errors" in _export(plan_file, "INDEX.md").read_text()


def test_an_unsafe_resource_name_is_not_written(runner, tmp_path, geolens, install):
    install({f"content/items/{C3}/resources": _resources("../../escape.txt")})
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", C3, "--token", TOKEN)

    assert result.exit_code == 0, result.output
    assert not (tmp_path / "escape.txt").exists()
    assert any(
        "unsafe" in e for e in _state(plan_file)["items"][C3]["export"]["errors"]
    )


def test_a_public_item_is_exported_anonymously(runner, tmp_path, geolens, install):
    portal = install()
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", C1)

    assert result.exit_code == 0, result.output
    assert all("x-esri-authorization" not in r.headers for r in portal.seen)
    assert (_export(plan_file, "web-mapping-application", C1) / "data.json").exists()


def test_a_rejected_token_stops_the_run(runner, tmp_path, geolens, install):
    token = secrets.token_urlsafe(16)
    install({f"content/items/{C3}": (498, {"error": {"code": 498}})})
    plan_file = _plan(tmp_path)

    result, payload = _migrate(runner, plan_file, "--only", C3, "--token", token)

    assert result.exit_code == 1
    assert "fresh token" in payload["stopped"]
    assert token not in result.output


@pytest.mark.parametrize(
    "name",
    [
        "../escape.txt",
        "a/../../escape.txt",
        "..\\escape.txt",
        "a/..\\b",
        "C:\\temp\\x",
        "C:/temp/x",
        "\\\\host\\share\\x",
        "/etc/passwd",
        "//host/share/x",
        "a//b",
        "./x",
        "a/./b",
        "line\nbreak",
        "",
    ],
)
def test_resource_names_that_could_leave_the_folder_on_any_platform_are_refused(name):
    from geolens_cli.arcgis_migrate_export import _safe_relative

    assert _safe_relative(name) is None


@pytest.mark.parametrize(
    "name", ["logo.png", "deep/a.bin", "notes/info.json", "a b#c.png"]
)
def test_ordinary_resource_names_are_accepted(name):
    from geolens_cli.arcgis_migrate_export import _safe_relative

    assert _safe_relative(name) is not None


def test_a_backslash_name_is_refused_end_to_end(runner, tmp_path, geolens, install):
    install({f"content/items/{C3}/resources": _resources("..\\..\\escape.txt")})
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", C3, "--token", TOKEN)

    assert result.exit_code == 0, result.output
    assert not list(tmp_path.rglob("escape.txt"))
    assert any(
        "unsafe" in e for e in _state(plan_file)["items"][C3]["export"]["errors"]
    )


@pytest.mark.parametrize(
    ("name", "body"),
    [
        ("big.json", b'{"apiKey": "SECRETKEYVALUE", "pad": "' + b"x" * 200 + b'"}'),
        ("broken.json", b'{"apiKey": "SECRETKEYVALUE", '),
        ("nb.ipynb", b'{"cells": [{"source": "token=SECRETKEYVALUE"'),
    ],
)
def test_json_that_cannot_be_redacted_is_never_saved(
    runner, tmp_path, geolens, install, monkeypatch, name, body
):
    monkeypatch.setattr("geolens_cli.arcgis_migrate_export.JSON_LIMIT", 100)
    install(
        {
            f"content/items/{C3}/resources": _resources(name),
            f"content/items/{C3}/resources/{name}": body,
        }
    )
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", C3, "--token", TOKEN)

    assert result.exit_code == 0, result.output
    assert not (_export(plan_file, "dashboard", C3) / "resources" / name).exists()
    for path in _export(plan_file).rglob("*"):
        if path.is_file():
            assert b"SECRETKEYVALUE" not in path.read_bytes()
    entry = _state(plan_file)["items"][C3]
    assert entry["export"]["partial"] is True
    assert any("can't be redacted" in e for e in entry["export"]["errors"])


def test_oversized_json_data_is_not_kept_raw(
    runner, tmp_path, geolens, install, monkeypatch
):
    monkeypatch.setattr("geolens_cli.arcgis_migrate_export.JSON_LIMIT", 100)
    install(
        {
            f"content/items/{C3}/data": b'{"apiKey": "SECRETKEYVALUE", "pad": "'
            + b"x" * 200
            + b'"}'
        }
    )
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", C3, "--token", TOKEN)

    assert result.exit_code == 0, result.output
    folder = _export(plan_file, "dashboard", C3)
    assert not (folder / "data.json").exists() and not (folder / "data.bin").exists()
    assert _state(plan_file)["items"][C3]["export"]["partial"] is True


def test_generated_files_count_against_the_cap(runner, tmp_path, geolens, install):
    install({f"content/items/{C3}/data": {"rows": ["x" * 100] * 4000}})
    plan_file = _plan(tmp_path)

    result, _ = _migrate(
        runner, plan_file, "--only", C3, "--token", TOKEN, "--export-cap-mb", "1"
    )

    assert result.exit_code == 0, result.output
    folder = _export(plan_file, "dashboard", C3)
    total = sum(p.stat().st_size for p in folder.rglob("*") if p.is_file())
    assert total <= 1024 * 1024
    assert _state(plan_file)["items"][C3]["export"]["bytes"] == total


def test_a_story_over_the_cap_is_not_saved(
    runner, tmp_path, geolens, install, monkeypatch
):
    data = json.loads((STORY_FIXTURE / "storymap_data.json").read_text())
    install({f"content/items/{C2}/data": data})
    monkeypatch.setattr(
        "geolens_cli.arcgis_migrate_export.render_storymap",
        lambda *args, **kwargs: "x" * (2 * 1024 * 1024),
    )
    plan_file = _plan(tmp_path, rows={C2: {"type": "StoryMap"}})

    result, _ = _migrate(
        runner, plan_file, "--only", C2, "--token", TOKEN, "--export-cap-mb", "1"
    )

    assert result.exit_code == 0, result.output
    assert not (_export(plan_file, "storymap", C2) / "story.md").exists()
    entry = _state(plan_file)["items"][C2]
    assert entry["export"]["partial"] is True and entry["export"]["story"] is False


def _with_preexisting(plan_file: Path, *parts: str) -> Path:
    path = _export(plan_file, *parts)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("old")
    path.chmod(0o644)
    return path


def test_files_that_already_exist_end_up_private(runner, tmp_path, geolens, install):
    install(
        {
            f"content/items/{C3}/resources": _resources("logo.png"),
            f"content/items/{C3}/resources/logo.png": b"PNG",
        }
    )
    plan_file = _plan(tmp_path)
    folder = ("dashboard", C3)
    old = [
        _with_preexisting(plan_file, *folder, "item.json"),
        _with_preexisting(plan_file, *folder, "data.json"),
        _with_preexisting(plan_file, *folder, "resources", "logo.png"),
        _with_preexisting(plan_file, "INDEX.md"),
    ]

    result, _ = _migrate(runner, plan_file, "--only", C3, "--token", TOKEN)

    assert result.exit_code == 0, result.output
    for path in old:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600, path
        assert path.read_text() != "old" or path.read_bytes() != b"old"


def test_a_crash_between_download_and_redaction_leaves_no_file(
    runner, tmp_path, geolens, install, monkeypatch
):
    install(
        {
            f"content/items/{C3}/data": {"apiKey": "SECRETKEYVALUE", "ok": 1},
            f"content/items/{C3}/resources": _resources("notes.json"),
            f"content/items/{C3}/resources/notes.json": {"apiKey": "SECRETKEYVALUE"},
        }
    )
    calls = {"n": 0}
    real = redact_json

    def crash_on_data(value, redactor):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("crash")
        return real(value, redactor)

    monkeypatch.setattr("geolens_cli.arcgis_migrate_export.redact_json", crash_on_data)
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", C3, "--token", TOKEN)

    assert result.exit_code == 1
    for path in _export(plan_file).rglob("*"):
        if path.is_file():
            assert b"SECRETKEYVALUE" not in path.read_bytes(), path
        assert not path.name.startswith("."), f"temporary file left: {path}"
    assert not (_export(plan_file, "dashboard", C3) / "data.json").exists()


def test_the_download_stage_is_removed_after_a_crash(
    runner, tmp_path, geolens, install, monkeypatch
):
    import tempfile

    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    install({f"content/items/{C3}/data": {"ok": 1}})
    monkeypatch.setattr(
        "geolens_cli.arcgis_migrate_export.redact_json",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("crash")),
    )
    plan_file = _plan(tmp_path)

    _migrate(runner, plan_file, "--only", C3, "--token", TOKEN)

    assert list(scratch.iterdir()) == []


def test_the_export_module_writes_files_only_through_the_private_writers():
    import ast

    from geolens_cli import arcgis_migrate_export as module

    tree = ast.parse(Path(module.__file__).read_text())
    forbidden = {"write_text", "write_bytes", "copy", "copyfile", "copy2", "move"}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        assert name not in forbidden, f"line {node.lineno}: {name}"
        if name in ("open", "fdopen"):
            mode = next(
                (a.value for a in node.args[1:2] if isinstance(a, ast.Constant)), "r"
            )
            assert not set(str(mode)) & set("wax+"), f"line {node.lineno}: open {mode}"


_SECRET_JSON = '{"apiKey": "SECRETKEYVALUE", "pad": "' + "x" * 200 + '"}'


@pytest.mark.parametrize(
    "body",
    [
        b"\xef\xbb\xbf" + _SECRET_JSON.encode(),
        b" " * 5000 + _SECRET_JSON.encode(),
        _SECRET_JSON.encode("utf-16"),
        _SECRET_JSON.encode("utf-16-le"),
        _SECRET_JSON.encode("utf-32"),
        b"\n\t " * 40 + _SECRET_JSON.encode(),
    ],
    ids=["utf8-bom", "long-whitespace", "utf16-bom", "utf16-le", "utf32", "mixed"],
)
def test_json_in_any_encoding_is_not_copied_raw(
    runner, tmp_path, geolens, install, monkeypatch, body
):
    monkeypatch.setattr("geolens_cli.arcgis_migrate_export.JSON_LIMIT", 100)
    install(
        {
            f"content/items/{C3}/resources": _resources("blob"),
            f"content/items/{C3}/resources/blob": body,
        }
    )
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", C3, "--token", TOKEN)

    assert result.exit_code == 0, result.output
    assert not (_export(plan_file, "dashboard", C3) / "resources" / "blob").exists()
    assert _state(plan_file)["items"][C3]["export"]["partial"] is True


def test_story_index_and_errors_are_fully_scrubbed(runner, tmp_path, geolens, install):
    data = json.loads((STORY_FIXTURE / "storymap_data.json").read_text())
    data["nodes"]["n-intro"]["data"]["text"] = (
        'See <a href="https://x.example/api?apiKey=SECRETKEYVALUE">the api</a>.'
    )
    install(
        {
            f"content/items/{C2}/data": data,
            f"content/items/{C2}/resources": _resources("a?apiKey=SECRETKEYVALUE.png"),
        }
    )
    plan_file = _plan(tmp_path, rows={C2: {"type": "StoryMap"}})

    result, _ = _migrate(runner, plan_file, "--only", C2, "--token", TOKEN)

    assert result.exit_code == 0, result.output
    for path in _export(plan_file).rglob("*"):
        if path.is_file():
            assert b"SECRETKEYVALUE" not in path.read_bytes(), path
    state = (plan_file.parent / "arcgis-migration-state.json").read_text()
    assert "SECRETKEYVALUE" not in state


def test_a_transient_failure_leaves_the_item_failed_and_a_rerun_completes_it(
    runner, tmp_path, geolens, install
):
    portal = install({f"content/items/{C3}/data": (503, {"error": {"code": 503}})})
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", C3, "--token", TOKEN)
    assert result.exit_code == 1
    entry = _state(plan_file)["items"][C3]
    assert entry["status"] == "failed" and "rerun to retry" in entry["error"]

    portal.routes[f"content/items/{C3}/data"] = {"title": "x"}
    result, _ = _migrate(runner, plan_file, "--only", C3, "--token", TOKEN)

    assert result.exit_code == 0, result.output
    assert _state(plan_file)["items"][C3]["status"] == "done"
    assert (_export(plan_file, "dashboard", C3) / "data.json").exists()


def test_item_json_over_the_cap_is_not_written(runner, tmp_path, geolens, install):
    install(
        {
            f"content/items/{C3}": {
                **json.loads(json.dumps(portal_routes()[f"content/items/{C3}"])),
                "description": "x" * (2 * 1024 * 1024),
            }
        }
    )
    plan_file = _plan(tmp_path)

    result, _ = _migrate(
        runner, plan_file, "--only", C3, "--token", TOKEN, "--export-cap-mb", "1"
    )

    assert result.exit_code == 0, result.output
    assert not (_export(plan_file, "dashboard", C3) / "item.json").exists()
    export = _state(plan_file)["items"][C3]["export"]
    assert export["partial"] is True and export["bytes"] <= 1024 * 1024


def test_a_retried_export_drops_files_the_new_attempt_does_not_make(
    runner, tmp_path, geolens, install
):
    install({f"content/items/{C3}/resources": _resources()})
    plan_file = _plan(tmp_path)
    stale = _export(plan_file, "dashboard", C3, "resources", "old.bin")
    stale.parent.mkdir(parents=True)
    stale.write_bytes(b"stale")

    result, _ = _migrate(runner, plan_file, "--only", C3, "--token", TOKEN)

    assert result.exit_code == 0, result.output
    assert not stale.exists()
    folder = _export(plan_file, "dashboard", C3)
    total = sum(p.stat().st_size for p in folder.rglob("*") if p.is_file())
    assert _state(plan_file)["items"][C3]["export"]["bytes"] == total


@pytest.mark.parametrize(
    "name",
    [
        "CON",
        "con.txt",
        "NUL",
        "Com1",
        "lpt9.log",
        "a/aux/b",
        "trailing.",
        "trailing ",
        "dir./file",
        "a<b",
        "a|b",
        'a"b',
        "a*b",
        "a?b.png",
    ],
)
def test_names_windows_cannot_store_are_refused(name):
    from geolens_cli.arcgis_migrate_export import _safe_relative

    assert _safe_relative(name) is None


@pytest.mark.parametrize("name", ["console.png", "communal.txt", "a.b.c", "x/y z.png"])
def test_names_that_only_resemble_reserved_ones_are_accepted(name):
    from geolens_cli.arcgis_migrate_export import _safe_relative

    assert _safe_relative(name) is not None


def test_a_resource_name_carrying_a_credential_never_reaches_a_file_or_a_note(
    runner, tmp_path, geolens, install
):
    token = secrets.token_urlsafe(16)
    names = [f"a.png?token={token}", f"logo-{token}.png", "b.png?apiKey=SECRETKEYVALUE"]
    install(
        {
            f"content/items/{C3}/resources": _resources(*names),
            **{f"content/items/{C3}/resources/{n}": b"PNG" for n in names},
        }
    )
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", C3, "--token", token)

    assert result.exit_code == 0, result.output
    for needle in (token, "SECRETKEYVALUE"):
        for path in _export(plan_file).rglob("*"):
            assert needle not in path.name, path
            if path.is_file():
                assert needle.encode() not in path.read_bytes(), path
        state = (plan_file.parent / "arcgis-migration-state.json").read_text()
        assert needle not in state and needle not in result.output
    errors = _state(plan_file)["items"][C3]["export"]["errors"]
    assert len([e for e in errors if "unsafe name" in e]) == 3


def _tree(folder: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(folder)): p.read_bytes()
        for p in sorted(folder.rglob("*"))
        if p.is_file()
    }


def test_a_failed_retry_leaves_the_earlier_bundle_untouched(
    runner, tmp_path, geolens, install
):
    portal = install(
        {
            f"content/items/{C3}/resources": _resources("logo.png"),
            f"content/items/{C3}/resources/logo.png": b"PNG",
        }
    )
    plan_file = _plan(tmp_path)
    result, _ = _migrate(runner, plan_file, "--only", C3, "--token", TOKEN)
    assert result.exit_code == 0, result.output
    folder = _export(plan_file, "dashboard", C3)
    before = _tree(folder)
    assert "resources/logo.png" in before

    state = _state(plan_file)
    state["items"][C3]["status"] = "failed"
    (plan_file.parent / "arcgis-migration-state.json").write_text(json.dumps(state))
    portal.routes[f"content/items/{C3}/data"] = (503, {"error": {"code": 503}})
    portal.routes[f"content/items/{C3}/resources"] = _resources()
    result, _ = _migrate(runner, plan_file, "--only", C3, "--token", TOKEN)

    assert result.exit_code == 1
    assert _tree(folder) == before
    assert not [p for p in folder.parent.iterdir() if p.name.startswith(".")]

    portal.routes[f"content/items/{C3}/data"] = {"title": "new"}
    result, _ = _migrate(runner, plan_file, "--only", C3, "--token", TOKEN)
    assert result.exit_code == 0, result.output
    assert "resources/logo.png" not in _tree(folder)


def test_a_swap_a_killed_run_left_half_done_is_recovered(
    runner, tmp_path, geolens, install
):
    install()
    plan_file = _plan(tmp_path)
    parent = _export(plan_file, "dashboard")
    parent.mkdir(parents=True)
    old = parent / f".{C3}.old-1"
    old.mkdir()
    (old / "item.json").write_text("{}")
    leftover = parent / f".{C3}.new-x"
    leftover.mkdir()
    (leftover / "junk").write_text("x")
    from geolens_cli.arcgis_migrate_export import _recover_leftovers

    _recover_leftovers(parent / C3)

    assert (parent / C3 / "item.json").read_text() == "{}"
    assert not leftover.exists() and not old.exists()


def test_a_local_write_error_fails_only_that_item(
    runner, tmp_path, geolens, install, monkeypatch
):
    install()

    def full_disk(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(
        "geolens_cli.arcgis_migrate_export.shutil.rmtree", lambda *a, **k: None
    )
    monkeypatch.setattr("geolens_cli.arcgis_migrate_export._redacted_text", full_disk)
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", C3, "--token", TOKEN)

    assert result.exit_code == 1
    entry = _state(plan_file)["items"][C3]
    assert entry["status"] == "failed" and "No space left" in entry["error"]


def test_a_resource_over_the_remaining_budget_does_not_stop_the_smaller_ones(
    runner, tmp_path, geolens, install
):
    install(
        {
            f"content/items/{C3}/resources": _resources("big.bin", "small.bin"),
            f"content/items/{C3}/resources/big.bin": b"x" * (2 * 1024 * 1024),
            f"content/items/{C3}/resources/small.bin": b"ok",
        }
    )
    plan_file = _plan(tmp_path)

    result, _ = _migrate(
        runner, plan_file, "--only", C3, "--token", TOKEN, "--export-cap-mb", "1"
    )

    assert result.exit_code == 0, result.output
    folder = _export(plan_file, "dashboard", C3) / "resources"
    assert not (folder / "big.bin").exists()
    assert (folder / "small.bin").read_bytes() == b"ok"
    assert _state(plan_file)["items"][C3]["export"]["partial"] is True


@pytest.mark.parametrize("step", ["_private_dirs", "_recover_leftovers", "_swap_in"])
def test_a_local_error_in_setup_or_the_swap_fails_only_that_item(
    runner, tmp_path, geolens, install, monkeypatch, step
):
    install()

    def broken(*args, **kwargs):
        raise OSError(13, "Permission denied")

    monkeypatch.setattr(f"geolens_cli.arcgis_migrate_export.{step}", broken)
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", C3, "--token", TOKEN)

    assert result.exit_code == 1
    entry = _state(plan_file)["items"][C3]
    assert entry["status"] == "failed" and "Permission denied" in entry["error"]
    assert not [p for p in _export(plan_file).rglob(f".{C3}.new-*") if p.exists()]


def test_a_failed_retry_keeps_the_earlier_exports_metadata(
    runner, tmp_path, geolens, install
):
    portal = install(
        {
            f"content/items/{C3}/resources": _resources("logo.png"),
            f"content/items/{C3}/resources/logo.png": b"PNG",
        }
    )
    plan_file = _plan(tmp_path)
    _migrate(runner, plan_file, "--only", C3, "--token", TOKEN)
    before = _state(plan_file)["items"][C3]["export"]
    state = _state(plan_file)
    state["items"][C3]["status"] = "failed"
    (plan_file.parent / "arcgis-migration-state.json").write_text(json.dumps(state))
    portal.routes[f"content/items/{C3}/data"] = (503, {"error": {"code": 503}})
    portal.routes[f"content/items/{C3}/resources"] = _resources()

    result, _ = _migrate(runner, plan_file, "--only", C3, "--token", TOKEN)

    assert result.exit_code == 1
    assert _state(plan_file)["items"][C3]["export"] == before


def test_a_failed_swap_puts_the_kept_bundle_back(tmp_path, monkeypatch):
    from geolens_cli.arcgis_migrate_export import _swap_in

    folder = tmp_path / "item"
    folder.mkdir()
    (folder / "item.json").write_text("old")
    build = tmp_path / ".item.new-1"
    build.mkdir()
    real = Path.rename

    def failing(self, target):
        if self == build:
            raise OSError(13, "Permission denied")
        return real(self, target)

    monkeypatch.setattr(Path, "rename", failing)

    with pytest.raises(OSError):
        _swap_in(build, folder)

    assert (folder / "item.json").read_text() == "old"
    assert not [p for p in tmp_path.iterdir() if ".old-" in p.name]


def test_story_links_only_images_that_were_saved(runner, tmp_path, geolens, install):
    data = json.loads((STORY_FIXTURE / "storymap_data.json").read_text())
    install(
        {
            f"content/items/{C2}/data": data,
            f"content/items/{C2}/resources": _resources("cover photo.jpg?token=abc"),
        }
    )
    plan_file = _plan(tmp_path, rows={C2: {"type": "StoryMap"}})

    result, _ = _migrate(runner, plan_file, "--only", C2, "--token", TOKEN)

    assert result.exit_code == 0, result.output
    text = (_export(plan_file, "storymap", C2) / "story.md").read_text()
    assert "![" not in text and "image not saved in the export" in text


def test_fallback_item_links_start_from_the_portal_root(
    runner, tmp_path, geolens, install
):
    data = json.loads((STORY_FIXTURE / "storymap_data.json").read_text())
    install({f"content/items/{C2}/data": data})
    plan_file = _plan(tmp_path, rows={C2: {"type": "StoryMap"}})
    plan = json.loads(plan_file.read_text())
    plan["portal"]["url"] += "/home"
    plan_file.write_text(json.dumps(plan))
    inventory = plan_file.parent / "arcgis-inventory.json"
    report = json.loads(inventory.read_text())
    report["portal"]["url"] = plan["portal"]["url"]
    inventory.write_text(json.dumps(report))

    result, _ = _migrate(runner, plan_file, "--only", C2)

    assert result.exit_code == 0, result.output
    text = (_export(plan_file, "storymap", C2) / "story.md").read_text()
    assert "/home/home/" not in text and "/home/item.html?id=" in text


def test_a_swap_whose_restore_also_fails_keeps_both_errors_and_the_backup(
    tmp_path, monkeypatch
):
    from geolens_cli.arcgis_migrate_export import _swap_in

    folder = tmp_path / "item"
    folder.mkdir()
    (folder / "item.json").write_text("old")
    build = tmp_path / ".item.new-1"
    build.mkdir()
    real = Path.rename
    state = {"moved": False}

    def failing(self, target):
        if self == folder and not state["moved"]:
            state["moved"] = True
            return real(self, target)
        raise OSError(13, "Permission denied")

    monkeypatch.setattr(Path, "rename", failing)

    with pytest.raises(OSError) as raised:
        _swap_in(build, folder)

    message = str(raised.value)
    assert "Permission denied" in message and "could not be moved back" in message
    backup = next(p for p in tmp_path.iterdir() if ".old-" in p.name)
    assert str(backup) in message and (backup / "item.json").read_text() == "old"


def test_recovery_never_deletes_the_only_copy_of_a_bundle(tmp_path):
    from geolens_cli.arcgis_migrate_export import _recover_leftovers

    folder = tmp_path / C3
    folder.mkdir()
    backup = tmp_path / f".{C3}.old-1"
    backup.mkdir()
    (backup / "item.json").write_text("only copy")
    trash = tmp_path / f".{C3}.trash-1"
    trash.mkdir()

    _recover_leftovers(folder)

    assert (backup / "item.json").read_text() == "only copy"
    assert not trash.exists()


def _exported_c3(runner, tmp_path, install, **routes):
    portal = install({f"content/items/{C3}/resources": _resources(), **routes})
    plan_file = _plan(tmp_path)
    result, _ = _migrate(runner, plan_file, "--only", C3, "--token", TOKEN)
    assert result.exit_code == 0, result.output
    return portal, plan_file


def _change_in_portal(portal, **fields) -> None:
    item = portal.routes[f"content/items/{C3}"]
    portal.routes[f"content/items/{C3}"] = {
        **item,
        "modified": item["modified"] + 60_000,
        **fields,
    }


def test_a_rerun_leaves_an_unchanged_bundle_alone(runner, tmp_path, geolens, install):
    portal, plan_file = _exported_c3(runner, tmp_path, install)
    assert (
        _state(plan_file)["items"][C3]["export"]["modified"]
        == (portal.routes[f"content/items/{C3}"]["modified"])
    )
    downloads = len(portal.requests_to(f"content/items/{C3}/data"))

    result, payload = _migrate(runner, plan_file, "--only", C3, "--token", TOKEN)

    assert result.exit_code == 0, result.output
    assert payload["refreshed"] == [C3] and payload["not_up_to_date"] == {}
    assert len(portal.requests_to(f"content/items/{C3}/data")) == downloads


@pytest.mark.parametrize("old_state", [False, True])
def test_a_bundle_the_portal_changed_since_is_exported_again(
    runner, tmp_path, geolens, install, old_state
):
    portal, plan_file = _exported_c3(runner, tmp_path, install)
    portal.routes[f"content/items/{C3}/data"] = {"title": "new"}
    if old_state:
        # A state file from before the change time was recorded.
        state = _state(plan_file)
        del state["items"][C3]["export"]["modified"]
        (plan_file.parent / "arcgis-migration-state.json").write_text(json.dumps(state))
    else:
        _change_in_portal(portal)

    result, payload = _migrate(runner, plan_file, "--only", C3, "--token", TOKEN)

    assert result.exit_code == 0, result.output
    assert payload["not_up_to_date"] == {}
    folder = _export(plan_file, "dashboard", C3)
    assert json.loads((folder / "data.json").read_text()) == {"title": "new"}
    recorded = _state(plan_file)["items"][C3]["export"]["modified"]
    assert recorded == portal.routes[f"content/items/{C3}"]["modified"]


def test_a_failed_export_of_a_changed_item_keeps_the_bundle_and_blocks_cutover(
    runner, tmp_path, geolens, install
):
    portal, plan_file = _exported_c3(runner, tmp_path, install)
    folder = _export(plan_file, "dashboard", C3)
    before = _tree(folder)
    plan = json.loads(plan_file.read_text())
    for item in plan["items"]:
        if item["id"] != C3:
            item["action"] = "skip"
    plan_file.write_text(json.dumps(plan))
    _change_in_portal(portal)
    portal.routes[f"content/items/{C3}/data"] = (503, {"error": {"code": 503}})

    result, payload = _migrate(runner, plan_file, "--token", TOKEN, "--cutover")

    assert result.exit_code == 1
    [reason] = payload["not_up_to_date"][C3]
    assert "exporting it again failed" in reason
    assert _tree(folder) == before
    assert payload["cutover"]["refused"] == ["unfinished-items"]


@pytest.mark.parametrize(
    "answer", [(500, {"error": {"code": 500}}), {"id": C3, "title": "no date"}]
)
def test_a_bundle_whose_item_change_time_cant_be_read_is_reported(
    runner, tmp_path, geolens, install, answer
):
    portal, plan_file = _exported_c3(runner, tmp_path, install)
    portal.routes[f"content/items/{C3}"] = answer

    result, payload = _migrate(runner, plan_file, "--only", C3, "--token", TOKEN)

    assert result.exit_code == 1
    assert payload["not_up_to_date"][C3]


@pytest.mark.parametrize("left", ["old", "nothing"])
def test_a_bundle_missing_from_its_path_is_put_back_or_exported_again(
    runner, tmp_path, geolens, install, left
):
    portal, plan_file = _exported_c3(runner, tmp_path, install)
    folder = _export(plan_file, "dashboard", C3)
    before = _tree(folder)
    if left == "old":
        # A run killed inside the swap, after the old bundle moved aside.
        folder.rename(folder.with_name(f".{C3}.old-4242"))
    else:
        shutil.rmtree(folder)

    result, payload = _migrate(runner, plan_file, "--only", C3, "--token", TOKEN)

    assert result.exit_code == 0, result.output
    assert payload["not_up_to_date"] == {}
    assert _tree(folder) == before


def test_a_missing_bundle_that_cant_be_exported_again_blocks_cutover(
    runner, tmp_path, geolens, install
):
    portal, plan_file = _exported_c3(runner, tmp_path, install)
    plan = json.loads(plan_file.read_text())
    for item in plan["items"]:
        if item["id"] != C3:
            item["action"] = "skip"
    plan_file.write_text(json.dumps(plan))
    shutil.rmtree(_export(plan_file, "dashboard", C3))
    portal.routes[f"content/items/{C3}/data"] = (503, {"error": {"code": 503}})

    result, payload = _migrate(runner, plan_file, "--token", TOKEN, "--cutover")

    assert result.exit_code == 1
    [reason] = payload["not_up_to_date"][C3]
    assert reason.startswith("its bundle is missing")
    assert payload["cutover"]["refused"] == ["unfinished-items"]


def test_a_partial_export_bundle_blocks_cutover(runner, tmp_path, geolens, install):
    install(
        {
            f"content/items/{C3}/resources": _resources("a.bin", "b.bin"),
            f"content/items/{C3}/resources/a.bin": b"x" * 600_000,
            f"content/items/{C3}/resources/b.bin": b"y" * 600_000,
        }
    )
    plan_file = _plan(tmp_path)
    plan = json.loads(plan_file.read_text())
    for item in plan["items"]:
        if item["id"] != C3:
            item["action"] = "skip"
    plan_file.write_text(json.dumps(plan))
    args = ("--token", TOKEN, "--export-cap-mb", "1")
    _migrate(runner, plan_file, *args)
    assert _state(plan_file)["items"][C3]["export"]["partial"] is True

    result, payload = _migrate(runner, plan_file, *args, "--cutover")

    assert result.exit_code == 1
    assert payload["cutover"]["refused"] == ["unfinished-items"]
    [check] = payload["cutover"]["checks"]
    [found] = check["items"]
    assert found["item"] == C3
    assert found["reason"].startswith("its export bundle is missing files: ")


def test_an_export_with_no_portal_connection_is_reported():
    from types import SimpleNamespace

    from geolens_cli.arcgis_migrate_export import refresh_export
    from geolens_cli.arcgis_migrate_state import ItemState

    ctx = SimpleNamespace(portal=None)
    item = {"id": C3, "type": "Dashboard"}

    assert refresh_export(ctx, item, ItemState(status="done")) == [
        "the run can't read this item from the portal to check it for changes"
    ]


def test_an_export_whose_change_time_cant_be_read_blocks_cutover(
    runner, tmp_path, geolens, install
):
    portal, plan_file = _exported_c3(runner, tmp_path, install)
    plan = json.loads(plan_file.read_text())
    for item in plan["items"]:
        if item["id"] != C3:
            item["action"] = "skip"
    plan_file.write_text(json.dumps(plan))
    portal.routes[f"content/items/{C3}"] = {"id": C3, "title": "no date"}

    result, payload = _migrate(runner, plan_file, "--token", TOKEN, "--cutover")

    assert result.exit_code == 1
    [reason] = payload["not_up_to_date"][C3]
    assert "doesn't say when the item last changed" in reason
    assert payload["cutover"]["refused"] == ["unfinished-items"]


@pytest.mark.parametrize(
    "damage", ["deleted", "truncated", "same_length", "no_file_list", "sizes_only"]
)
def test_a_bundle_missing_a_file_it_recorded_is_exported_again(
    runner, tmp_path, geolens, install, damage
):
    portal, plan_file = _exported_c3(runner, tmp_path, install)
    folder = _export(plan_file, "dashboard", C3)
    before = _tree(folder)
    if damage == "deleted":
        (folder / "item.json").unlink()
    elif damage == "truncated":
        (folder / "data.json").write_text("{}")
    elif damage == "same_length":
        data = (folder / "data.json").read_bytes()
        (folder / "data.json").write_bytes(b"X" * len(data))
    elif damage == "sizes_only":
        # A record from before the digests were kept.
        state = _state(plan_file)
        recorded = state["items"][C3]["export"]["files"]
        state["items"][C3]["export"]["files"] = {
            name: entry["size"] for name, entry in recorded.items()
        }
        (plan_file.parent / "arcgis-migration-state.json").write_text(json.dumps(state))
    else:
        # A record from before the file list was kept.
        state = _state(plan_file)
        del state["items"][C3]["export"]["files"]
        (plan_file.parent / "arcgis-migration-state.json").write_text(json.dumps(state))
    downloads = len(portal.requests_to(f"content/items/{C3}/data"))

    result, payload = _migrate(runner, plan_file, "--only", C3, "--token", TOKEN)

    assert result.exit_code == 0, result.output
    assert payload["not_up_to_date"] == {}
    assert len(portal.requests_to(f"content/items/{C3}/data")) == downloads + 1
    assert _tree(folder) == before
    assert set(_state(plan_file)["items"][C3]["export"]["files"]) == set(before)


def test_a_bundle_missing_a_file_that_cant_be_exported_again_blocks_cutover(
    runner, tmp_path, geolens, install
):
    portal, plan_file = _exported_c3(runner, tmp_path, install)
    plan = json.loads(plan_file.read_text())
    for item in plan["items"]:
        if item["id"] != C3:
            item["action"] = "skip"
    plan_file.write_text(json.dumps(plan))
    (_export(plan_file, "dashboard", C3) / "item.json").unlink()
    portal.routes[f"content/items/{C3}/data"] = (503, {"error": {"code": 503}})

    result, payload = _migrate(runner, plan_file, "--token", TOKEN, "--cutover")

    assert result.exit_code == 1
    [reason] = payload["not_up_to_date"][C3]
    assert reason.startswith("its bundle is missing")
    assert payload["cutover"]["refused"] == ["unfinished-items"]


def test_a_bundle_recorded_with_no_files_is_exported_again(
    runner, tmp_path, geolens, install
):
    portal, plan_file = _exported_c3(runner, tmp_path, install)
    folder = _export(plan_file, "dashboard", C3)
    # An empty folder matches an empty record, but proves nothing was saved.
    shutil.rmtree(folder)
    folder.mkdir()
    state = _state(plan_file)
    state["items"][C3]["export"]["files"] = {}
    (plan_file.parent / "arcgis-migration-state.json").write_text(json.dumps(state))
    downloads = len(portal.requests_to(f"content/items/{C3}/data"))

    result, payload = _migrate(runner, plan_file, "--only", C3, "--token", TOKEN)

    assert result.exit_code == 0, result.output
    assert len(portal.requests_to(f"content/items/{C3}/data")) == downloads + 1
    assert (folder / "item.json").exists()


@pytest.mark.parametrize(
    ("item_type", "name", "expected"),
    [
        ("CSV", None, "data.csv"),
        ("PDF", "Report.PDF", "data.pdf"),
        ("Image Service", None, "data.bin"),
        ("Image", None, "data.bin"),
        ("Microsoft Excel", None, "data.bin"),
        ("CSV", "../../etc/passwd", "data.csv"),
        ("Feature Service", "notes.tar.gz", "data.gz"),
        ("Image Service", "a/b\\evil.sh;rm", "data.bin"),
        ("Image Service", "x.json", "data.bin"),
        ("Image Service", "x.waytoolongext", "data.bin"),
    ],
)
def test_a_raw_file_keeps_its_type_and_never_a_portal_path(item_type, name, expected):
    full = {"name": name} if name is not None else {}

    assert export_module._raw_name({"type": item_type}, full) == expected


@pytest.mark.parametrize(
    ("action", "defaults", "expected"),
    [
        ("export_only", {"action": "export_only"}, "Source file of Layer"),
        ("export_only", None, "Source file of Layer"),
        ("import_file", {"action": "export_only"}, "No equivalent in GeoLens."),
        ("import_file", {"action": "import_file"}, "Source file of Layer"),
    ],
)
def test_the_hosted_layer_note_follows_the_items_current_action(
    tmp_path, action, defaults, expected
):
    state = MigrationState(tmp_path / "s.json", "p", "i", str, persist=False)
    item = {"id": D1, "type": "CSV", "action": action, "superseded_by": C1}
    if defaults is not None:
        item["defaults"] = defaults
    plan = {"items": [item, {"id": C1, "title": "Layer"}]}

    assert export_module.item_replacement(item, plan, state).startswith(expected)


def _dashboard_plan(map_ids, map_widgets):
    maps = [{"id": m, "type": "Web Map", "title": f"Map {m}"} for m in [C2, C3]]
    dash = {"id": D1, "type": "Dashboard", "action": "export_only", "reason": "read"}
    if map_widgets is not None:
        dash["map_widgets"] = map_widgets
        dash["map_widget_maps"] = list(map_ids)
    return dash, {"items": [dash, *maps]}


def _note(tmp_path, map_ids, map_widgets):
    state = MigrationState(tmp_path / "s.json", "p", "i", str, persist=False)
    dash, plan = _dashboard_plan(map_ids, map_widgets)
    return export_module.item_replacement(dash, plan, state)


def test_a_dashboard_with_no_map_widget_is_to_be_rebuilt_with_the_map_hidden(tmp_path):
    note = _note(tmp_path, [], 0)

    assert "It has no map widget: rebuild it with the map hidden" in note
    assert "histogram" in note and "API-only" not in note


def test_a_dashboard_with_several_maps_names_only_the_maps_its_widgets_show(tmp_path):
    note = _note(tmp_path, [C2, C3], 2)

    assert f"It has 2 map widgets on Map {C2}, Map {C3}" in note
    assert "convert it to a single-map dashboard or split it" in note


def test_two_map_widgets_on_one_web_map_still_ask_for_a_split(tmp_path):
    note = _note(tmp_path, [C2], 2)

    assert f"It has 2 map widgets on Map {C2}:" in note
    assert f"Map {C3}" not in note


def test_a_one_map_widget_dashboard_gets_only_the_general_note(tmp_path):
    assert _note(tmp_path, [C2], 1) == export_module.replacement_note("Dashboard")


def test_a_dashboard_whose_widgets_were_not_read_says_the_count_is_unknown(tmp_path):
    note = _note(tmp_path, [], None)

    assert "Its map widgets could not be counted" in note
    assert "with none, rebuild it with the map hidden" in note
    assert "map widgets (" not in note


def test_one_widget_that_shows_two_maps_gets_its_own_wording(tmp_path):
    note = _note(tmp_path, [C2, C3], 1)

    assert f"Its map widget shows 2 maps (Map {C2}, Map {C3})" in note
    assert "map widgets (" not in note
    assert "convert it to a single-map dashboard or split it" in note


def _item_with_keywords(item_id: str, *keywords: str) -> dict:
    return {**_routes()[f"content/items/{item_id}"], "typeKeywords": list(keywords)}


_DRAFT = "draft_1.json"
_DRAFT_KEYWORDS = ("StoryMap", "smstatusdraft", f"smdraftresourceid:{_DRAFT}")


def _draft_story(runner, tmp_path, install, *, resource: bool):
    data = json.loads((STORY_FIXTURE / "storymap_data.json").read_text())
    routes = {
        f"content/items/{C2}": _item_with_keywords(C2, *_DRAFT_KEYWORDS),
        f"content/items/{C2}/data": (404, {"error": {"code": 404}}),
        f"content/items/{C2}/resources": _resources(*([_DRAFT] if resource else [])),
    }
    if resource:
        routes[f"content/items/{C2}/resources/{_DRAFT}"] = data
    install(routes)
    plan_file = _plan(tmp_path, rows={C2: {"type": "StoryMap"}})
    result, _ = _migrate(runner, plan_file, "--only", C2)
    assert result.exit_code == 0, result.output
    return plan_file


def test_an_unpublished_story_is_rendered_from_its_draft_resource(
    runner, tmp_path, geolens, install
):
    plan_file = _draft_story(runner, tmp_path, install, resource=True)

    story = _export(plan_file, "storymap", C2) / "story.md"
    lines = story.read_text().splitlines()
    assert "Unpublished draft" in lines[0]
    assert "# Open Space Theme" in lines
    assert _state(plan_file)["items"][C2]["export"]["story"] is True


def test_an_unpublished_story_without_its_draft_is_said_so_in_the_index(
    runner, tmp_path, geolens, install
):
    plan_file = _draft_story(runner, tmp_path, install, resource=False)

    assert not (_export(plan_file, "storymap", C2) / "story.md").exists()
    index = (_export(plan_file) / "INDEX.md").read_text()
    assert "unpublished draft with no story.md" in index
    assert "no draft resource was saved" in index
    assert "story.md keeps the story text" not in index


def test_the_index_names_the_saved_draft_when_it_cannot_be_rendered(
    runner, tmp_path, geolens, install
):
    install(
        {
            f"content/items/{C2}": _item_with_keywords(C2, *_DRAFT_KEYWORDS),
            f"content/items/{C2}/data": (404, {"error": {"code": 404}}),
            f"content/items/{C2}/resources": _resources(_DRAFT),
            f"content/items/{C2}/resources/{_DRAFT}": {"nodes": "broken"},
        }
    )
    plan_file = _plan(tmp_path, rows={C2: {"type": "StoryMap"}})

    result, _ = _migrate(runner, plan_file, "--only", C2)

    assert result.exit_code == 0, result.output
    assert not (_export(plan_file, "storymap", C2) / "story.md").exists()
    index = (_export(plan_file) / "INDEX.md").read_text()
    assert f"its draft is saved as resources/{_DRAFT}" in index


_COLLECTION = {"layers": [{"featureSet": {"features": []}}]}
_FC_ROW = {"type": "Feature Collection", "class": "partial"}


@pytest.mark.parametrize("old_plan", [False, True])
def test_a_feature_collection_is_exported_with_its_json(
    runner, tmp_path, geolens, install, old_plan
):
    install({f"content/items/{C2}/data": _COLLECTION})
    plan_file = _plan(
        tmp_path, rows={C2: {**_FC_ROW, "reason": "data_file_import_candidate"}}
    )
    plan = json.loads(plan_file.read_text())
    item = next(i for i in plan["items"] if i["id"] == C2)
    assert item["action"] == "export_only"
    if old_plan:
        item["action"] = "import_file"
        item["depends_on"] = []
        plan_file.write_text(json.dumps(plan))

    result, _ = _migrate(runner, plan_file, "--only", C2)

    assert result.exit_code == 0, result.output
    folder = _export(plan_file, "feature-collection", C2)
    assert json.loads((folder / "data.json").read_text()) == _COLLECTION
    index = (_export(plan_file) / "INDEX.md").read_text()
    assert "upload that file" in index


def test_a_type_with_no_file_extension_is_not_blamed_on_arcgis_json(
    runner, tmp_path, geolens, install
):
    install()
    plan_file = _plan(tmp_path, rows={C2: {"type": "Image"}})
    plan = json.loads(plan_file.read_text())
    next(i for i in plan["items"] if i["id"] == C2)["action"] = "import_file"
    plan_file.write_text(json.dumps(plan))

    result, payload = _migrate(runner, plan_file, "--only", C2)

    notes = json.dumps(payload)
    assert "ArcGIS JSON" not in notes
    assert "not a data file GeoLens can import" in notes


@pytest.mark.parametrize(
    ("item_type", "name", "expected"),
    [
        ("GeoPackage", "layers.gpkg", "upload data.gpkg as a dataset"),
        ("WFS", None, "imports WFS services by URL"),
    ],
)
def test_the_index_says_how_to_bring_in_what_geolens_takes(
    runner, tmp_path, geolens, install, item_type, name, expected
):
    routes = {f"content/items/{C2}/data": b"PK"}
    if name:
        routes[f"content/items/{C2}"] = {
            **_routes()[f"content/items/{C2}"],
            "name": name,
        }
    install(routes)
    plan_file = _plan(tmp_path, rows={C2: {"type": item_type}})

    result, _ = _migrate(runner, plan_file, "--only", C2)

    assert result.exit_code == 0, result.output
    index = (_export(plan_file) / "INDEX.md").read_text()
    assert expected in index
    assert "No equivalent in GeoLens." not in index


def test_a_web_map_exported_because_its_data_could_not_be_read_says_so(tmp_path):
    state = MigrationState(tmp_path / "s.json", "p", "i", str, persist=False)
    item = {
        "id": D1,
        "type": "Web Map",
        "action": "export_only",
        "reason": "x" + plan_module.UNREAD_DEPENDENCIES,
    }

    note = export_module.item_replacement(item, {"items": [item]}, state)

    assert "could not be read" in note
    assert "No equivalent" not in note


def test_a_draft_that_cannot_be_read_is_an_export_error_cutover_refuses(
    runner, tmp_path, geolens, install
):
    plan_file = _draft_story(runner, tmp_path, install, resource=False)

    export = _state(plan_file)["items"][C2]["export"]
    assert any("draft resource could not be read" in e for e in export["errors"])
    plan = json.loads(plan_file.read_text())
    for item in plan["items"]:
        if item["id"] != C2:
            item["action"] = "skip"
    plan_file.write_text(json.dumps(plan))
    result, payload = _migrate(runner, plan_file, "--cutover")
    assert payload["cutover"]["refused"] == ["unfinished-items"]


def test_a_story_exported_before_drafts_were_read_is_exported_again_once(
    runner, tmp_path, geolens, install
):
    plan_file = _draft_story(runner, tmp_path, install, resource=True)
    state_path = plan_file.parent / "arcgis-migration-state.json"
    state = _state(plan_file)
    for key in ("draft", "draft_resource"):
        del state["items"][C2]["export"][key]
    story = _export(plan_file, "storymap", C2) / "story.md"
    state_path.write_text(json.dumps(state))

    result, _ = _migrate(runner, plan_file, "--only", C2, "--token", TOKEN)

    assert result.exit_code == 0, result.output
    assert "draft" in _state(plan_file)["items"][C2]["export"]
    before = story.stat().st_mtime_ns
    _migrate(runner, plan_file, "--only", C2, "--token", TOKEN)
    assert story.stat().st_mtime_ns == before


@pytest.mark.parametrize(
    ("item_type", "name"),
    [
        ("GeoJson", "data.json"),
        ("Shapefile", "data.zip"),
        ("File Geodatabase", "data.zip"),
    ],
)
def test_a_dataset_type_saved_as_json_or_zip_gets_the_upload_line(
    tmp_path, item_type, name
):
    state = MigrationState(tmp_path / "s.json", "p", "i", str, persist=False)
    state.items[D1] = ItemState(export={"files": {name: {}}})
    item = {"id": D1, "type": item_type, "action": "export_only"}

    note = export_module.item_replacement(item, {"items": [item]}, state)

    assert f"upload {name}" in note


def test_other_json_and_zip_files_are_not_called_datasets(tmp_path):
    state = MigrationState(tmp_path / "s.json", "p", "i", str, persist=False)
    state.items[D1] = ItemState(export={"files": {"data.json": {}, "data.zip": {}}})
    item = {"id": D1, "type": "Code Sample2", "action": "export_only"}

    note = export_module.item_replacement(item, {"items": [item]}, state)

    assert "upload" not in note


_BAD_COLLECTIONS = {
    "404": (404, {"error": {"code": 404}}),
    "400": (400, {"error": {"code": 400}}),
    "null": b"null",
    "scalar": b"5",
    "empty object": b"{}",
    "empty list": b"[]",
    "not json": b"plain text",
}


def _collection_plan(tmp_path: Path, legacy: bool) -> Path:
    plan_file = _plan(
        tmp_path, rows={C2: {**_FC_ROW, "reason": "data_file_import_candidate"}}
    )
    if legacy:
        plan = json.loads(plan_file.read_text())
        for item in plan["items"]:
            if item["id"] == C2:
                item["action"] = "import_file"
        plan_file.write_text(json.dumps(plan))
    return plan_file


def _run_c2(runner, plan_file: Path, *extra: str):
    return _migrate(runner, plan_file, "--only", C2, "--token", TOKEN, *extra)


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("kind", list(_BAD_COLLECTIONS))
def test_a_feature_collection_without_a_usable_payload_fails_and_blocks_cutover(
    runner, tmp_path, geolens, install, kind, legacy
):
    install({f"content/items/{C2}/data": _BAD_COLLECTIONS[kind]})
    plan_file = _collection_plan(tmp_path, legacy)

    result, _ = _run_c2(runner, plan_file)

    assert result.exit_code == 1
    assert _state(plan_file)["items"][C2]["status"] == "failed"
    plan = json.loads(plan_file.read_text())
    for item in plan["items"]:
        if item["id"] != C2:
            item["action"] = "skip"
    plan_file.write_text(json.dumps(plan))
    _, payload = _migrate(runner, plan_file, "--token", TOKEN, "--cutover")
    assert payload["cutover"]["refused"] == ["unfinished-items"]


@pytest.mark.parametrize("legacy", [False, True])
def test_a_valid_collection_with_no_features_is_usable(
    runner, tmp_path, geolens, install, legacy
):
    install({f"content/items/{C2}/data": _COLLECTION})
    plan_file = _collection_plan(tmp_path, legacy)

    result, _ = _run_c2(runner, plan_file)

    assert result.exit_code == 0, result.output
    errors = _state(plan_file)["items"][C2]["export"]["errors"]
    assert not [e for e in errors if e.startswith("data")]


@pytest.mark.parametrize("kind", ["404", "null"])
def test_a_collection_that_lost_its_data_keeps_the_earlier_bundle_and_recovers(
    runner, tmp_path, geolens, install, kind
):
    portal = install({f"content/items/{C2}/data": _COLLECTION})
    plan_file = _collection_plan(tmp_path, False)
    result, _ = _run_c2(runner, plan_file)
    assert result.exit_code == 0, result.output
    folder = _export(plan_file, "feature-collection", C2)
    before = _tree(folder)
    item = portal.routes[f"content/items/{C2}"]
    portal.routes[f"content/items/{C2}"] = {
        **item,
        "modified": item["modified"] + 60_000,
    }
    portal.routes[f"content/items/{C2}/data"] = _BAD_COLLECTIONS[kind]

    result, _ = _run_c2(runner, plan_file)

    assert result.exit_code == 1
    assert _tree(folder) == before
    portal.routes[f"content/items/{C2}/data"] = _COLLECTION
    result, _ = _run_c2(runner, plan_file)
    assert result.exit_code == 0, result.output
    assert _state(plan_file)["items"][C2]["status"] == "done"


@pytest.mark.parametrize("kind", ["malformed", "forbidden", "oversized"])
@pytest.mark.parametrize("refresh", [False, True])
def test_a_collection_whose_data_was_not_saved_fails_and_keeps_the_earlier_bundle(
    runner, tmp_path, geolens, install, monkeypatch, kind, refresh
):
    portal = install({f"content/items/{C2}/data": _COLLECTION})
    plan_file = _collection_plan(tmp_path, False)
    folder = _export(plan_file, "feature-collection", C2)
    if refresh:
        result, _ = _run_c2(runner, plan_file)
        assert result.exit_code == 0, result.output
        before = _tree(folder)
        modified = _state(plan_file)["items"][C2]["export"]["modified"]
        item = portal.routes[f"content/items/{C2}"]
        portal.routes[f"content/items/{C2}"] = {
            **item,
            "modified": item["modified"] + 60_000,
        }
    bad = {
        "malformed": b'{"layers": [',
        "forbidden": (403, {"error": {"code": 403}}),
        "oversized": b'{"layers": []}' + b" " * 64,
    }[kind]
    portal.routes[f"content/items/{C2}/data"] = bad
    if kind == "oversized":
        monkeypatch.setattr(export_module, "JSON_LIMIT", 32)

    result, payload = _run_c2(runner, plan_file)

    assert result.exit_code == 1
    if refresh:
        assert payload["not_up_to_date"][C2]
        assert _tree(folder) == before
        assert _state(plan_file)["items"][C2]["export"]["modified"] == modified
    else:
        assert _state(plan_file)["items"][C2]["status"] == "failed"


def test_an_exhausted_export_budget_fails_a_collection(
    runner, tmp_path, geolens, install
):
    install({f"content/items/{C2}/data": b'{"layers": []}' + b" " * 1_200_000})
    plan_file = _collection_plan(tmp_path, False)

    result, _ = _run_c2(runner, plan_file, "--export-cap-mb", "1")

    assert result.exit_code == 1
    assert _state(plan_file)["items"][C2]["status"] == "failed"


def test_an_older_plans_feature_collection_is_treated_as_export_only(
    runner, tmp_path, geolens, install
):
    outcomes = []
    for legacy, skipped_before in [(False, False), (True, False), (True, True)]:
        sub = tmp_path / f"{legacy}-{skipped_before}"
        sub.mkdir()
        install(
            {
                f"content/items/{C2}/data": _COLLECTION,
                f"content/items/{C2}/resources": _resources(),
            }
        )
        plan_file = _collection_plan(sub, legacy)
        if skipped_before:
            state = {
                "schema_version": "1",
                "portal_url": json.loads(plan_file.read_text())["portal"]["url"],
                "geolens_instance": layers.GEOLENS_INSTANCE,
                "items": {C2: {"status": "skipped"}},
            }
            (sub / "arcgis-migration-state.json").write_text(json.dumps(state))
        result, _ = _run_c2(runner, plan_file)
        assert result.exit_code == 0, result.output
        entry = _state(plan_file)["items"][C2]
        outcomes.append((entry["status"], entry["export"]["files"].keys()))
        plan = json.loads(plan_file.read_text())
        for item in plan["items"]:
            if item["id"] != C2:
                item["action"] = "skip"
        plan_file.write_text(json.dumps(plan))
        _, payload = _migrate(runner, plan_file, "--token", TOKEN, "--cutover")
        assert "unfinished-items" not in payload["cutover"]["refused"]
    assert len({(s, tuple(sorted(f))) for s, f in outcomes}) == 1


WMS_URL = "https://wms.example.gov/service"


def test_an_item_added_by_url_without_a_file_ends_done_with_its_url_indexed(
    runner, tmp_path, geolens, install
):
    install(
        {
            f"content/items/{D2}/data": NO_FILE_PAGE,
            f"content/items/{D2}/resources": _resources(),
        }
    )
    plan_file = _plan(tmp_path, rows={D2: {"type": "KML"}})

    result, _ = _migrate(runner, plan_file, "--only", D2, "--token", TOKEN)

    assert result.exit_code == 0, result.output
    entry = _state(plan_file)["items"][D2]
    assert entry["status"] == "done" and entry["export"]["errors"] == []
    folder = _export(plan_file, "kml", D2)
    assert sorted(p.name for p in folder.iterdir()) == ["item.json"]
    index = _export(plan_file, "INDEX.md").read_text()
    assert f"Points to {WMS_URL}" in index and "no data file was saved" in index


def test_any_other_500_on_the_data_leaves_the_export_to_retry(
    runner, tmp_path, geolens, install
):
    install(
        {f"content/items/{C3}/data": (500, b"<html><title>Server Error</title></html>")}
    )
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", C3, "--token", TOKEN)

    assert result.exit_code == 1
    entry = _state(plan_file)["items"][C3]
    assert entry["status"] == "failed" and "rerun to retry" in entry["error"]


def test_an_empty_data_answer_saves_no_data_file(runner, tmp_path, geolens, install):
    install({f"content/items/{D2}/data": b""})
    plan_file = _plan(tmp_path)

    result, _ = _migrate(runner, plan_file, "--only", D2, "--token", TOKEN)

    assert result.exit_code == 0, result.output
    folder = _export(plan_file, "wms", D2)
    assert sorted(p.name for p in folder.iterdir()) == ["item.json"]
    assert "no data file was saved" in _export(plan_file, "INDEX.md").read_text()


def test_a_recorded_empty_data_file_is_dropped_by_the_next_run(
    runner, tmp_path, geolens, install
):
    portal = install({f"content/items/{D2}/data": b""})
    plan_file = _plan(tmp_path)
    assert _migrate(runner, plan_file, "--only", D2, "--token", TOKEN)[0].exit_code == 0
    folder = _export(plan_file, "wms", D2)
    (folder / "data.bin").write_bytes(b"")
    state = _state(plan_file)
    state["items"][D2]["export"]["files"]["data.bin"] = {
        "size": 0,
        "sha256": hashlib.sha256(b"").hexdigest(),
    }
    (plan_file.parent / "arcgis-migration-state.json").write_text(json.dumps(state))
    downloads = len(portal.requests_to(f"content/items/{D2}/data"))

    result, _ = _migrate(runner, plan_file, "--only", D2, "--token", TOKEN)

    assert result.exit_code == 0, result.output
    assert len(portal.requests_to(f"content/items/{D2}/data")) == downloads + 1
    assert sorted(p.name for p in folder.iterdir()) == ["item.json"]
    assert set(_state(plan_file)["items"][D2]["export"]["files"]) == {"item.json"}


def test_the_dashboard_note_names_the_widgets_geolens_has():
    note = export_module.replacement_note("Dashboard")
    has, _, missing = note.partition("full page")

    for widget in ("pie chart", "table", "feature list"):
        assert widget in has
    assert "lists" not in missing
