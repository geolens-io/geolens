"""`geolens arcgis migrate`: an ArcGIS StoryMap becomes a GeoLens story."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from geolens_cli import arcgis_plan as plan_module
from geolens_cli.arcgis_migrate_stories import _Sync
from geolens_cli.arcgis_migrate_report import unmet_dependencies
from geolens_cli.arcgis_story_convert import Block
from geolens_cli.arcgis_migrate_state import ItemState, MigrationState

from . import test_arcgis_migrate_export as export_tests
from . import test_arcgis_migrate_layers as layers
from .arcgis_fake import C2
from .test_arcgis_migrate_export import TOKEN, _export, _plan, _resources
from .test_arcgis_migrate_layers import OPERATOR, _migrate, _state
from .test_arcgis_migrate_webmaps import _map

geolens = layers.geolens
quick = layers.quick
install = export_tests.install

FIXTURES = Path(__file__).parent / "fixtures" / "arcgis_story"
MAP1_ITEM, MAP2_ITEM = "b1" * 16, "b3" * 16
MAP1, MAP2 = str(uuid.uuid4()), str(uuid.uuid4())
PARCELS_LAYER = str(uuid.uuid4())
JPEG = b"\xff\xd8\xff\xe0 a photo"
CREATED = "2026-12-16T09:00:00Z"


class FakeStories:
    """The stories API, in memory: drafts with revisions, uploads, search."""

    def __init__(self, fake) -> None:
        self.fake = fake
        self.stories: dict[str, dict] = {}
        self.uploads: list[bytes] = []
        self.tick = 0
        self.started = datetime.now(UTC)
        fake.routes["POST /stories/"] = self.create
        fake.routes["GET /stories/"] = self.list

    def _stamp(self) -> str:
        self.tick += 1
        return (self.started + timedelta(seconds=self.tick)).isoformat()

    def create(self, seen):
        body = seen.json()
        story_id = str(uuid.uuid4())
        made = self._stamp()
        self.stories[story_id] = {
            "title": body["title"],
            "summary": body.get("summary"),
            "revision": 1,
            "created_at": made,
            "updated_at": made,
            "published_at": None,
            "document": {"version": 1, "chapters": []},
        }
        routes = self.fake.routes
        routes[f"GET /stories/{story_id}/draft"] = lambda s: self.draft(story_id)
        routes[f"PUT /stories/{story_id}/draft"] = lambda s: self.save(story_id, s)
        routes[f"PATCH /stories/{story_id}"] = lambda s: self.patch(story_id, s)
        routes[f"POST /stories/{story_id}/assets"] = lambda s: self.upload(s)
        return 201, self.draft(story_id)

    def _fields(self, story_id: str) -> dict:
        story = self.stories[story_id]
        return {
            "id": story_id,
            "title": story["title"],
            "summary": story["summary"],
            "visibility": "private",
            "created_by": OPERATOR,
            "published_at": story["published_at"],
            "cover_asset_id": None,
            "created_at": story["created_at"],
            "updated_at": story["updated_at"],
            "can_edit": True,
        }

    def draft(self, story_id: str) -> dict:
        story = self.stories[story_id]
        return {
            **self._fields(story_id),
            "revision": story["revision"],
            "document": story["document"],
            "groups": [],
        }

    def save(self, story_id: str, seen):
        body = seen.json()
        story = self.stories[story_id]
        if body["revision"] != story["revision"]:
            detail = {"code": "stale_revision", "message": "changed"}
            return 409, {"title": "Conflict", "status": 409, "detail": detail}
        story["document"] = body["document"]
        story["revision"] += 1
        story["updated_at"] = self._stamp()
        return self.draft(story_id)

    def patch(self, story_id: str, seen):
        self.stories[story_id].update(seen.json())
        self.stories[story_id]["updated_at"] = self._stamp()
        return {**self._fields(story_id), "document": None}

    def upload(self, seen):
        self.uploads.append(seen.body)
        return 201, {
            "id": str(uuid.uuid4()),
            "width": 1,
            "height": 1,
            "byte_size": len(seen.body),
            "created_at": CREATED,
        }

    def list(self, seen):
        query = parse_qs(urlsplit(seen.url).query)
        search = query.get("search", [""])[0]
        limit = int(query.get("limit", ["50"])[0])
        found = [
            {**self._fields(story_id), "chapter_count": 0}
            for story_id, story in self.stories.items()
            if search in (story["summary"] or "") or search in story["title"]
        ]
        return {"stories": found[:limit], "total": len(found)}

    def edit(self, story_id: str) -> None:
        """A save someone makes in the GeoLens story editor."""
        story = self.stories[story_id]
        story["revision"] += 1
        story["updated_at"] = self._stamp()

    def change(self, story_id: str, **fields) -> None:
        """A title, summary or publish change: the row moves, the draft doesn't."""
        self.stories[story_id].update(fields, updated_at=self._stamp())

    def only(self) -> dict:
        [story] = self.stories.values()
        return story


@pytest.fixture
def stories(geolens) -> FakeStories:
    return FakeStories(geolens)


def _storymap(install, **routes):
    data = json.loads((FIXTURES / "storymap_scenes.json").read_text())
    return install(
        {
            f"content/items/{C2}/data": data,
            f"content/items/{C2}/resources": _resources("photo.jpg"),
            f"content/items/{C2}/resources/photo.jpg": JPEG,
            **routes,
        }
    )


def _maps_state(plan_file: Path, maps: dict | None = None) -> None:
    """A state file where both web maps the story shows are migrated."""
    entries = maps or {
        MAP1_ITEM: {
            "status": "done",
            "map_id": MAP1,
            "layer_ids": {"parcels-op": PARCELS_LAYER},
        },
        MAP2_ITEM: {"status": "done", "map_id": MAP2},
    }
    (plan_file.parent / "arcgis-migration-state.json").write_text(
        json.dumps(
            {
                "schema_version": "7",
                "portal_url": json.loads(plan_file.read_text())["portal"]["url"],
                "geolens_instance": layers.GEOLENS_INSTANCE,
                "items": entries,
            }
        )
    )


def _ready(tmp_path, install, maps: dict | None = None, **routes):
    portal = _storymap(install, **routes)
    plan_file = _plan(tmp_path, rows={C2: {"type": "StoryMap"}})
    _maps_state(plan_file, maps)
    return portal, plan_file


def _run(runner, plan_file):
    return _migrate(runner, plan_file, "--only", C2, "--token", TOKEN)


def _story_record(plan_file) -> dict:
    return _state(plan_file)["items"][C2]["story"]


def _change_in_portal(portal, data: dict) -> None:
    item = portal.routes[f"content/items/{C2}"]
    portal.routes[f"content/items/{C2}"] = {**item, "modified": item["modified"] + 1}
    portal.routes[f"content/items/{C2}/data"] = data


def test_a_storymap_becomes_a_private_draft_with_matching_chapters_and_scenes(
    runner, tmp_path, geolens, install, stories
):
    _, plan_file = _ready(tmp_path, install)

    result, _ = _run(runner, plan_file)

    assert result.exit_code == 0, result.output
    story = stories.only()
    planned = next(
        i for i in json.loads(plan_file.read_text())["items"] if i["id"] == C2
    )
    assert story["title"] == (planned["target"]["title"] or planned["title"])
    assert not (story["summary"] or "").startswith("arcgis-storymap:")
    chapters = story["document"]["chapters"]
    assert [c.get("title") for c in chapters] == ["Open Space", "Waterbodies", None]
    intro, photo = chapters[0]["blocks"]
    assert intro["config"]["text"] == "Read the **report** or this."
    assert story["summary"] == "How parcels protect water."
    assert "javascript" not in intro["config"]["text"]
    assert photo["type"] == "image"
    assert photo["config"] == {"alt": "A lake at dawn", "caption": "Round Valley"}
    assert stories.uploads and JPEG in stories.uploads[0]
    assert "scene" not in chapters[0]
    first, second = chapters[1]["scene"], chapters[2]["scene"]
    assert first["map_id"] == MAP1
    assert first["layer_visibility"] == {PARCELS_LAYER: False}
    assert first["camera"]["center"] == pytest.approx([-74.111011, 40.57599])
    assert second["map_id"] == MAP2
    assert second["camera"]["zoom"] == 12.0 and second["camera"]["bearing"] == -30.0
    assert [b["config"]["text"] for b in chapters[1]["blocks"]] == [
        "*Conservation map*",
        "Streams and lakes.",
    ]
    entry = _state(plan_file)["items"][C2]
    story_id = entry["story"]["id"]
    assert story_id in stories.stories
    assert any("private draft" in n and story_id in n for n in entry["notes"])
    # The export keeps story.md as before.
    assert (_export(plan_file, "storymap", C2) / "story.md").exists()


def test_a_node_type_with_no_equivalent_is_named_in_the_loss_report(
    runner, tmp_path, geolens, install, stories
):
    _, plan_file = _ready(tmp_path, install)

    result, _ = _run(runner, plan_file)

    assert result.exit_code == 0, result.output
    entry = _state(plan_file)["items"][C2]
    assert entry["loss_report_path"] == f"story-loss/{C2}.json"
    report = json.loads((plan_file.parent / entry["loss_report_path"]).read_text())
    assert report["summary"]["timeline"] == 1
    assert report["summary"]["embed"] == 1
    timeline = next(i for i in report["items"] if i["type"] == "timeline")
    assert timeline["node"] == "n-timeline"
    # The layer the node shows but the GeoLens map doesn't have.
    assert any(i["kind"] == "layer_not_in_map" for i in report["items"])
    assert any("not yet published" in n for n in report["notes"])
    written = json.loads(
        (plan_file.parent / "arcgis-migration-report.json").read_text()
    )
    kinds = {f["kind"] for f in written["follow_ups"] if f["item"] == C2}
    assert {"story_draft", "story_losses"} <= kinds


def test_a_second_run_makes_no_second_story_and_writes_nothing_unchanged(
    runner, tmp_path, geolens, install, stories
):
    _, plan_file = _ready(tmp_path, install)
    _run(runner, plan_file)
    revision = stories.only()["revision"]

    result, payload = _run(runner, plan_file)

    assert result.exit_code == 0, result.output
    assert len(stories.stories) == 1
    assert stories.only()["revision"] == revision
    assert payload["not_up_to_date"] == {}


def test_a_rerun_after_the_storymap_changed_updates_the_same_story(
    runner, tmp_path, geolens, install, stories
):
    portal, plan_file = _ready(tmp_path, install)
    _run(runner, plan_file)
    data = json.loads((FIXTURES / "storymap_scenes.json").read_text())
    data["nodes"]["n-after"]["data"]["text"] = "Streams, lakes and wetlands."
    _change_in_portal(portal, data)

    result, payload = _run(runner, plan_file)

    assert result.exit_code == 0, result.output
    assert len(stories.stories) == 1
    blocks = stories.only()["document"]["chapters"][1]["blocks"]
    assert blocks[1]["config"]["text"] == "Streams, lakes and wetlands."
    assert payload["not_up_to_date"] == {}


def test_a_story_edited_in_geolens_is_left_alone_and_the_report_says_so(
    runner, tmp_path, geolens, install, stories
):
    portal, plan_file = _ready(tmp_path, install)
    _run(runner, plan_file)
    story_id = _story_record(plan_file)["id"]
    stories.edit(story_id)
    edited = dict(stories.only())
    data = json.loads((FIXTURES / "storymap_scenes.json").read_text())
    data["nodes"]["n-after"]["data"]["text"] = "Changed in ArcGIS."
    _change_in_portal(portal, data)

    result, payload = _run(runner, plan_file)

    # Not up to date with ArcGIS, which the run's exit status says too.
    assert result.exit_code == 1, result.output
    assert stories.only() == edited
    [reason] = payload["not_up_to_date"][C2]
    assert story_id in reason and "changed in GeoLens" in reason


def test_an_edited_story_with_nothing_new_to_carry_is_noted(
    runner, tmp_path, geolens, install, stories
):
    _, plan_file = _ready(tmp_path, install)
    _run(runner, plan_file)
    story_id = _story_record(plan_file)["id"]
    stories.edit(story_id)
    revision = stories.only()["revision"]

    result, payload = _run(runner, plan_file)

    assert result.exit_code == 0, result.output
    assert stories.only()["revision"] == revision
    assert payload["not_up_to_date"] == {}
    notes = _state(plan_file)["items"][C2]["notes"]
    assert any("changed in GeoLens since the last run" in n for n in notes)


def test_a_create_whose_answer_was_lost_is_adopted_not_made_again(
    runner, tmp_path, geolens, install, stories
):
    _, plan_file = _ready(tmp_path, install)
    create = stories.create

    def lost(seen):
        create(seen)
        raise httpx.ReadTimeout("lost")

    geolens.routes["POST /stories/"] = lost
    result, _ = _run(runner, plan_file)
    assert result.exit_code != 0
    assert "marker" in _story_record(plan_file)
    geolens.routes["POST /stories/"] = create

    result, _ = _run(runner, plan_file)

    assert result.exit_code == 0, result.output
    story = stories.only()
    assert len(stories.stories) == 1
    assert story["document"]["chapters"]
    assert not (story["summary"] or "").startswith("arcgis-storymap:")
    assert "marker" not in _story_record(plan_file)


def test_a_draft_save_whose_answer_was_lost_is_recognised_on_the_rerun(
    runner, tmp_path, geolens, install, stories
):
    _, plan_file = _ready(tmp_path, install)
    create = stories.create

    def create_then_lose_the_save(seen):
        status, body = create(seen)
        story_id = body["id"]
        save = geolens.routes[f"PUT /stories/{story_id}/draft"]

        def lost(s):
            save(s)
            raise httpx.ReadTimeout("lost")

        geolens.routes[f"PUT /stories/{story_id}/draft"] = lost
        return status, body

    geolens.routes["POST /stories/"] = create_then_lose_the_save
    result, _ = _run(runner, plan_file)
    assert result.exit_code != 0
    story_id = _story_record(plan_file)["id"]
    revision = stories.only()["revision"]
    geolens.routes[f"PUT /stories/{story_id}/draft"] = lambda s: stories.save(
        story_id, s
    )

    result, payload = _run(runner, plan_file)

    assert result.exit_code == 0, result.output
    assert len(stories.stories) == 1
    # The loss report the lost answer held back is written with the story.
    assert stories.only()["revision"] == revision + 1
    record = _story_record(plan_file)
    assert record["revision"] == revision + 1 and "saving" not in record
    entry = _state(plan_file)["items"][C2]
    assert not any("changed in GeoLens" in n for n in entry["notes"])
    report = json.loads((plan_file.parent / entry["loss_report_path"]).read_text())
    assert report["summary"]["timeline"] == 1

    result, _ = _run(runner, plan_file)

    assert stories.only()["revision"] == revision + 1


def test_a_map_that_did_not_migrate_becomes_a_link_and_a_loss(
    runner, tmp_path, geolens, install, stories
):
    _, plan_file = _ready(
        tmp_path,
        install,
        maps={
            MAP1_ITEM: {"status": "failed", "error": "boom"},
            MAP2_ITEM: {"status": "done", "map_id": MAP2},
        },
    )

    result, payload = _run(runner, plan_file)

    # The failed web map is retried and fails again; the story goes on.
    assert payload["failed"] == [MAP1_ITEM], result.output
    assert _state(plan_file)["items"][C2]["status"] == "done"
    chapters = stories.only()["document"]["chapters"]
    assert "scene" not in chapters[1]
    assert chapters[1]["blocks"][0]["config"]["text"].startswith(
        "[Map: Conservation map]("
    )
    assert chapters[2]["scene"]["map_id"] == MAP2
    entry = _state(plan_file)["items"][C2]
    report = json.loads((plan_file.parent / entry["loss_report_path"]).read_text())
    [lost] = [i for i in report["items"] if i["kind"] == "map_not_migrated"]
    assert MAP1_ITEM in lost["detail"] and "failed to migrate" in lost["detail"]


def test_a_storymap_does_not_wait_on_a_web_map_that_failed(tmp_path):
    items = {
        C2: {
            "id": C2,
            "type": "StoryMap",
            "depends_on": [MAP1_ITEM],
            "action": "export_only",
        },
        MAP1_ITEM: {
            "id": MAP1_ITEM,
            "type": "Web Map",
            "depends_on": [],
            "action": plan_module.IMPORT_MAP,
        },
    }
    state = MigrationState(tmp_path / "s.json", "p", "i", str, persist=False)
    state.items[MAP1_ITEM] = ItemState(status="failed")

    assert unmet_dependencies(items[C2], items, state) == []
    dashboard = {**items[C2], "type": "Dashboard"}
    assert unmet_dependencies(dashboard, items, state) == [MAP1_ITEM]
    state.items[MAP1_ITEM] = ItemState(status="pending")
    assert unmet_dependencies(items[C2], items, state) == [MAP1_ITEM]


def test_a_storymap_does_not_wait_on_a_web_map_that_cannot_run(tmp_path):
    service = "a1" * 16
    items = {
        C2: {
            "id": C2,
            "type": "StoryMap",
            "depends_on": [MAP1_ITEM],
            "action": "export_only",
        },
        MAP1_ITEM: {
            "id": MAP1_ITEM,
            "type": "Web Map",
            "depends_on": [service],
            "action": plan_module.IMPORT_MAP,
        },
        service: {
            "id": service,
            "type": "Feature Service",
            "depends_on": [],
            "action": plan_module.IMPORT_LAYERS,
        },
    }
    state = MigrationState(tmp_path / "s.json", "p", "i", str, persist=False)
    state.items[service] = ItemState(status="failed")

    # The web map waits on the failed service; the StoryMap goes on.
    assert unmet_dependencies(items[MAP1_ITEM], items, state) == [service]
    assert unmet_dependencies(items[C2], items, state) == []
    dashboard = {**items[C2], "type": "Dashboard"}
    assert unmet_dependencies(dashboard, items, state) == [MAP1_ITEM]
    state.items[service] = ItemState(status="done")
    assert unmet_dependencies(items[C2], items, state) == [MAP1_ITEM]
    items[MAP1_ITEM]["unlisted"] = True
    assert unmet_dependencies(items[C2], items, state) == []


def test_a_story_whose_first_save_failed_gets_no_publish_follow_up(
    runner, tmp_path, geolens, install, stories
):
    _, plan_file = _ready(tmp_path, install)
    create = stories.create

    def create_then_break_the_save(seen):
        status, body = create(seen)
        geolens.routes[f"PUT /stories/{body['id']}/draft"] = _broken
        return status, body

    geolens.routes["POST /stories/"] = create_then_break_the_save

    result, _ = _run(runner, plan_file)

    assert result.exit_code != 0
    assert "id" in _story_record(plan_file)
    written = json.loads(
        (plan_file.parent / "arcgis-migration-report.json").read_text()
    )
    kinds = {f["kind"] for f in written["follow_ups"] if f["item"] == C2}
    assert "story_draft" not in kinds


def test_a_change_only_to_what_is_left_out_rewrites_the_loss_report(
    runner, tmp_path, geolens, install, stories
):
    portal, plan_file = _ready(tmp_path, install)
    _run(runner, plan_file)
    data = json.loads((FIXTURES / "storymap_scenes.json").read_text())
    data["nodes"]["n-timeline2"] = {"type": "timeline", "data": {}}
    data["nodes"]["n-root"]["children"].append("n-timeline2")
    _change_in_portal(portal, data)

    result, payload = _run(runner, plan_file)

    assert result.exit_code == 0, result.output
    entry = _state(plan_file)["items"][C2]
    report = json.loads((plan_file.parent / entry["loss_report_path"]).read_text())
    assert report["summary"]["timeline"] == 2
    assert payload["not_up_to_date"] == {}


def _bare_sync(tmp_path) -> _Sync:
    sync = object.__new__(_Sync)
    sync.folder = tmp_path
    sync.losses = []
    sync.images, sync.converted = {}, {}
    sync.block_images, sync.image_nodes = {}, {}
    sync.record = {"assets": {}}
    sync.full = None
    return sync


def test_an_image_that_cannot_be_read_is_a_loss_not_a_crash(tmp_path):
    (tmp_path / "resources" / "photos").mkdir(parents=True)
    sync = _bare_sync(tmp_path)

    sync._read_image(Block("b1", "image", resource="photos", node="n-img"))

    [lost] = sync.losses
    assert (lost["node"], lost["kind"]) == ("n-img", "image_not_exported")
    assert not sync.block_images


def test_an_image_gone_before_its_upload_is_a_loss_not_a_crash(tmp_path):
    sync = _bare_sync(tmp_path)
    sync.images["sha"] = (tmp_path / "resources" / "photo.jpg", "jpeg")
    sync.image_nodes["sha"] = "n-img"

    sync._upload(str(uuid.uuid4()), "sha")

    [lost] = sync.losses
    assert lost["kind"] == "image_not_exported" and "photo.jpg" in lost["detail"]


def test_a_gif_keeps_its_first_frame_and_the_report_says_so(
    runner, tmp_path, geolens, install, stories
):
    gif = (FIXTURES / "interlaced.gif").read_bytes()
    _, plan_file = _ready(
        tmp_path, install, **{f"content/items/{C2}/resources/photo.jpg": gif}
    )

    result, _ = _run(runner, plan_file)

    assert result.exit_code == 0, result.output
    [upload] = stories.uploads
    assert b"\x89PNG\r\n\x1a\n" in upload and b"GIF89a" not in upload
    entry = _state(plan_file)["items"][C2]
    report = json.loads((plan_file.parent / entry["loss_report_path"]).read_text())
    assert any(i["kind"] == "gif_first_frame" for i in report["items"])


def test_a_geolens_without_stories_keeps_the_export_and_says_so(
    runner, tmp_path, geolens, install
):
    _, plan_file = _ready(tmp_path, install)

    result, _ = _run(runner, plan_file)

    assert result.exit_code == 0, result.output
    entry = _state(plan_file)["items"][C2]
    assert entry["status"] == "done"
    assert any("no stories API" in n for n in entry["notes"])
    assert (_export(plan_file, "storymap", C2) / "story.md").exists()


def _broken(seen):
    return 500, {"title": "boom", "status": 500, "detail": "boom"}


def _refuse_uploads(stories):
    """GeoLens refuses the upload for now, not the image."""

    def refused(seen):
        detail = {"code": "forbidden", "message": "not now"}
        return 403, {"title": "Forbidden", "status": 403, "detail": detail}

    stories.upload = refused


@pytest.mark.parametrize(
    "change",
    [
        {"title": "Renamed in GeoLens"},
        {"summary": "Written in GeoLens"},
        {"published_at": "2026-12-16T11:00:00Z"},
    ],
    ids=["title", "summary", "publish"],
)
def test_a_story_changed_outside_its_draft_is_left_alone(
    runner, tmp_path, geolens, install, stories, change
):
    portal, plan_file = _ready(tmp_path, install)
    _run(runner, plan_file)
    story_id = _story_record(plan_file)["id"]
    stories.change(story_id, **change)
    before = json.loads(json.dumps(stories.only()))
    data = json.loads((FIXTURES / "storymap_scenes.json").read_text())
    data["nodes"]["n-after"]["data"]["text"] = "Changed in ArcGIS."
    _change_in_portal(portal, data)

    result, payload = _run(runner, plan_file)

    assert result.exit_code == 1, result.output
    assert stories.only() == before
    assert C2 in payload["not_up_to_date"]
    written = json.loads(
        (plan_file.parent / "arcgis-migration-report.json").read_text()
    )
    kinds = {f["kind"] for f in written["follow_ups"] if f["item"] == C2}
    assert "story_draft" not in kinds


def test_an_edit_saved_while_the_run_writes_is_kept(
    runner, tmp_path, geolens, install, stories
):
    portal, plan_file = _ready(tmp_path, install)
    _run(runner, plan_file)
    story_id = _story_record(plan_file)["id"]
    data = json.loads((FIXTURES / "storymap_scenes.json").read_text())
    data["nodes"]["n-after"]["data"]["text"] = "Changed in ArcGIS."
    _change_in_portal(portal, data)

    def editor_first(seen):
        stories.edit(story_id)
        return stories.save(story_id, seen)

    geolens.routes[f"PUT /stories/{story_id}/draft"] = editor_first

    result, payload = _run(runner, plan_file)

    assert result.exit_code == 1, result.output
    assert "Changed in ArcGIS." not in json.dumps(stories.only()["document"])
    [reason] = payload["not_up_to_date"][C2]
    assert "while the run wrote it" in reason


def test_a_create_adopted_after_someone_changed_it_is_left_alone(
    runner, tmp_path, geolens, install, stories
):
    _, plan_file = _ready(tmp_path, install)
    create = stories.create

    def lost(seen):
        create(seen)
        raise httpx.ReadTimeout("lost")

    geolens.routes["POST /stories/"] = lost
    _run(runner, plan_file)
    geolens.routes["POST /stories/"] = create
    [story_id] = stories.stories
    mine = {
        "version": 1,
        "chapters": [
            {
                "id": "11111111-1111-4111-8111-111111111111",
                "title": "Mine",
                "blocks": [],
            }
        ],
    }
    stories.only()["document"] = mine
    stories.edit(story_id)

    result, payload = _run(runner, plan_file)

    # The handler's problem exits as a refresh's does.
    assert result.exit_code == 1, result.output
    assert len(stories.stories) == 1
    assert stories.only()["document"] == mine
    assert story_id in payload["not_up_to_date"][C2][0]
    assert _story_record(plan_file)["id"] == story_id

    result, _ = _run(runner, plan_file)

    assert len(stories.stories) == 1
    assert stories.only()["document"] == mine


def test_a_lost_save_is_not_adopted_when_an_edit_has_the_same_outline(
    runner, tmp_path, geolens, install, stories
):
    portal, plan_file = _ready(tmp_path, install)
    _run(runner, plan_file)
    story_id = _story_record(plan_file)["id"]
    data = json.loads((FIXTURES / "storymap_scenes.json").read_text())
    data["nodes"]["n-map1"]["data"]["extent"]["xmax"] = -8250000
    _change_in_portal(portal, data)
    geolens.routes[f"PUT /stories/{story_id}/draft"] = _broken
    _run(runner, plan_file)
    assert "saving" in _story_record(plan_file)
    # One editor save that reframes chapter 2: revision + 1, same chapters
    # and blocks.
    stories.only()["document"]["chapters"][1]["scene"]["camera"]["zoom"] = 3.0
    stories.edit(story_id)
    geolens.routes[f"PUT /stories/{story_id}/draft"] = lambda s: stories.save(
        story_id, s
    )
    _run(runner, plan_file)
    data["nodes"]["n-after"]["data"]["text"] = "Later text."
    _change_in_portal(portal, data)

    _run(runner, plan_file)

    chapter = stories.only()["document"]["chapters"][1]
    assert chapter["scene"]["camera"]["zoom"] == 3.0


def test_a_summary_written_while_the_marker_stands_is_kept(
    runner, tmp_path, geolens, install, stories
):
    _, plan_file = _ready(tmp_path, install)
    create = stories.create

    def create_then_break_patch(seen):
        status, body = create(seen)
        geolens.routes[f"PATCH /stories/{body['id']}"] = _broken
        return status, body

    geolens.routes["POST /stories/"] = create_then_break_patch
    _run(runner, plan_file)
    [story_id] = stories.stories
    assert "marker" in _story_record(plan_file)
    geolens.routes["POST /stories/"] = create
    stories.change(story_id, summary="Written by the owner")
    geolens.routes[f"PATCH /stories/{story_id}"] = lambda s: stories.patch(story_id, s)

    _run(runner, plan_file)

    assert stories.only()["summary"] == "Written by the owner"


def test_a_refused_image_neither_rewrites_nor_holds_back_the_story(
    runner, tmp_path, geolens, install, stories
):
    _refuse_uploads(stories)
    _, plan_file = _ready(tmp_path, install)
    _run(runner, plan_file)
    revision = stories.only()["revision"]

    result, _ = _run(runner, plan_file)

    assert result.exit_code == 0, result.output
    assert stories.only()["revision"] == revision

    stories.edit(_story_record(plan_file)["id"])
    result, payload = _run(runner, plan_file)

    assert result.exit_code == 0, result.output
    assert payload["not_up_to_date"] == {}


def test_an_image_accepted_later_is_added_on_a_rerun(
    runner, tmp_path, geolens, install, stories
):
    upload = stories.upload
    _refuse_uploads(stories)
    _, plan_file = _ready(tmp_path, install)
    _run(runner, plan_file)
    assert "image" not in json.dumps(stories.only()["document"])
    stories.upload = upload

    result, _ = _run(runner, plan_file)

    assert result.exit_code == 0, result.output
    [photo] = [
        b
        for b in stories.only()["document"]["chapters"][0]["blocks"]
        if b["type"] == "image"
    ]
    assert photo["config"]["alt"] == "A lake at dawn"


def test_a_scene_map_readable_later_is_added_on_a_rerun(
    runner, tmp_path, geolens, install, stories
):
    _, plan_file = _ready(tmp_path, install)
    save = stories.save

    def refuse_map2(story_id, seen):
        chapters = seen.json()["document"]["chapters"]
        if any((c.get("scene") or {}).get("map_id") == MAP2 for c in chapters):
            detail = {"code": "story_maps_not_found", "map_ids": [MAP2]}
            return 422, {"title": "Unprocessable", "status": 422, "detail": detail}
        return save(story_id, seen)

    stories.save = refuse_map2
    geolens.routes[f"GET /maps/{MAP2}"] = (404, {"detail": "Not found"})
    _run(runner, plan_file)
    assert "scene" not in stories.only()["document"]["chapters"][2]
    revision = stories.only()["revision"]

    _run(runner, plan_file)
    assert stories.only()["revision"] == revision

    stories.save = save
    geolens.routes[f"GET /maps/{MAP2}"] = {**_map(), "id": MAP2}
    _run(runner, plan_file)

    assert stories.only()["document"]["chapters"][2]["scene"]["map_id"] == MAP2


def test_a_loss_report_that_cannot_be_written_is_reported_on_the_item(
    runner, tmp_path, geolens, install, stories
):
    portal, plan_file = _ready(tmp_path, install)
    _run(runner, plan_file)
    data = json.loads((FIXTURES / "storymap_scenes.json").read_text())
    data["nodes"]["n-after"]["data"]["text"] = "Changed."
    _change_in_portal(portal, data)
    loss_dir = plan_file.parent / "story-loss"
    for f in loss_dir.iterdir():
        f.unlink()
    loss_dir.rmdir()
    loss_dir.write_text("not a folder")

    result, payload = _run(runner, plan_file)

    assert "unexpected error" not in result.output
    assert result.exit_code == 1
    assert "loss report" in payload["not_up_to_date"][C2][0]


def test_layer_visibility_is_capped_at_what_a_scene_holds(
    runner, tmp_path, geolens, install, stories
):
    layer_ids = {f"op-{n}": str(uuid.uuid4()) for n in range(510)}
    data = json.loads((FIXTURES / "storymap_scenes.json").read_text())
    data["nodes"]["n-map1"]["data"]["mapLayers"] = [
        {"id": op, "visible": True} for op in layer_ids
    ]
    _, plan_file = _ready(
        tmp_path,
        install,
        maps={
            MAP1_ITEM: {"status": "done", "map_id": MAP1, "layer_ids": layer_ids},
            MAP2_ITEM: {"status": "done", "map_id": MAP2},
        },
        **{f"content/items/{C2}/data": data},
    )

    result, _ = _run(runner, plan_file)

    assert result.exit_code == 0, result.output
    scene = stories.only()["document"]["chapters"][1]["scene"]
    assert len(scene["layer_visibility"]) == 500
    entry = _state(plan_file)["items"][C2]
    report = json.loads((plan_file.parent / entry["loss_report_path"]).read_text())
    assert any(i["kind"] == "layer_cap" for i in report["items"])


def test_a_story_deleted_in_geolens_is_not_made_again_or_followed_up(
    runner, tmp_path, geolens, install, stories
):
    portal, plan_file = _ready(tmp_path, install)
    _run(runner, plan_file)
    story_id = _story_record(plan_file)["id"]
    geolens.routes[f"GET /stories/{story_id}/draft"] = (
        404,
        layers._problem(404, "gone"),
    )
    data = json.loads((FIXTURES / "storymap_scenes.json").read_text())
    data["nodes"]["n-after"]["data"]["text"] = "Changed in ArcGIS."
    _change_in_portal(portal, data)

    result, payload = _run(runner, plan_file)

    assert result.exit_code == 1, result.output
    assert len(stories.stories) == 1
    assert "gone from GeoLens" in payload["not_up_to_date"][C2][0]
    written = json.loads(
        (plan_file.parent / "arcgis-migration-report.json").read_text()
    )
    kinds = {f["kind"] for f in written["follow_ups"] if f["item"] == C2}
    assert "story_draft" not in kinds


def _lose_the_create(geolens, stories):
    create = stories.create

    def lost(seen):
        create(seen)
        raise httpx.ReadTimeout("lost")

    geolens.routes["POST /stories/"] = lost
    return create


def test_a_lost_create_whose_marker_was_replaced_is_found_by_title(
    runner, tmp_path, geolens, install, stories
):
    _, plan_file = _ready(tmp_path, install)
    create = _lose_the_create(geolens, stories)
    _run(runner, plan_file)
    geolens.routes["POST /stories/"] = create
    [story_id] = stories.stories
    stories.change(story_id, summary="Written by the owner")

    result, payload = _run(runner, plan_file)

    # Named for the operator, not taken: a title doesn't prove it is ours.
    assert result.exit_code == 1, result.output
    assert list(stories.stories) == [story_id]
    assert stories.only()["document"]["chapters"] == []
    assert "id" not in _story_record(plan_file)
    assert story_id in payload["not_up_to_date"][C2][0]

    stories.change(story_id, title="Someone else's story")
    result, _ = _run(runner, plan_file)

    assert result.exit_code == 0, result.output
    assert len(stories.stories) == 2
    assert stories.stories[story_id]["document"]["chapters"] == []


def test_several_stories_that_may_be_a_lost_create_make_none(
    runner, tmp_path, geolens, install, stories
):
    _, plan_file = _ready(tmp_path, install)
    create = _lose_the_create(geolens, stories)
    _run(runner, plan_file)
    geolens.routes["POST /stories/"] = create
    [story_id] = stories.stories
    title = stories.only()["title"]
    stories.change(story_id, summary="Written by the owner")
    stories.create(SimpleNamespace(json=lambda: {"title": title, "summary": None}))

    result, payload = _run(runner, plan_file)

    assert result.exit_code == 1, result.output
    assert len(stories.stories) == 2
    [reason] = payload["not_up_to_date"][C2]
    assert all(sid in reason for sid in stories.stories)


def test_a_create_that_never_landed_is_made_on_the_rerun(
    runner, tmp_path, geolens, install, stories
):
    _, plan_file = _ready(tmp_path, install)
    create = stories.create

    def unreached(seen):
        raise httpx.ConnectError("down")

    geolens.routes["POST /stories/"] = unreached
    _run(runner, plan_file)
    geolens.routes["POST /stories/"] = create

    result, _ = _run(runner, plan_file)

    assert result.exit_code == 0, result.output
    assert len(stories.stories) == 1
    assert stories.only()["document"]["chapters"]


def test_a_summary_replacement_whose_answer_was_lost_is_accepted(
    runner, tmp_path, geolens, install, stories
):
    _, plan_file = _ready(tmp_path, install)
    create = stories.create

    def create_then_lose_the_patch(seen):
        status, body = create(seen)
        story_id = body["id"]

        def lost(s):
            stories.patch(story_id, s)
            raise httpx.ReadTimeout("lost")

        geolens.routes[f"PATCH /stories/{story_id}"] = lost
        return status, body

    geolens.routes["POST /stories/"] = create_then_lose_the_patch
    _run(runner, plan_file)
    [story_id] = stories.stories
    geolens.routes["POST /stories/"] = create
    geolens.routes[f"PATCH /stories/{story_id}"] = lambda s: stories.patch(story_id, s)

    result, payload = _run(runner, plan_file)

    assert result.exit_code == 0, result.output
    assert stories.only()["document"]["chapters"]
    assert payload["not_up_to_date"] == {}


def test_an_edit_after_a_failed_loss_report_is_not_blamed_on_an_interrupted_run(
    runner, tmp_path, geolens, install, stories
):
    portal, plan_file = _ready(tmp_path, install)
    _run(runner, plan_file)
    data = json.loads((FIXTURES / "storymap_scenes.json").read_text())
    data["nodes"]["n-after"]["data"]["text"] = "Changed."
    _change_in_portal(portal, data)
    loss_dir = plan_file.parent / "story-loss"
    for f in loss_dir.iterdir():
        f.unlink()
    loss_dir.rmdir()
    loss_dir.write_text("not a folder")
    _run(runner, plan_file)
    stories.edit(_story_record(plan_file)["id"])
    data["nodes"]["n-after"]["data"]["text"] = "Changed again."
    _change_in_portal(portal, data)

    result, payload = _run(runner, plan_file)

    [reason] = payload["not_up_to_date"][C2]
    assert "interrupted run" not in reason
    assert "changed in GeoLens since" in reason


def test_an_image_refused_for_its_type_is_not_sent_again(
    runner, tmp_path, geolens, install, stories
):
    sent = []

    def refused(seen):
        sent.append(seen)
        detail = {"code": "story_image_unsupported", "message": "nope"}
        return 415, {"title": "Unsupported", "status": 415, "detail": detail}

    stories.upload = refused
    portal, plan_file = _ready(tmp_path, install)
    _run(runner, plan_file)
    _run(runner, plan_file)
    data = json.loads((FIXTURES / "storymap_scenes.json").read_text())
    data["nodes"]["n-after"]["data"]["text"] = "Changed."
    _change_in_portal(portal, data)

    result, _ = _run(runner, plan_file)

    assert result.exit_code == 0, result.output
    assert len(sent) == 1
    entry = _state(plan_file)["items"][C2]
    report = json.loads((plan_file.parent / entry["loss_report_path"]).read_text())
    assert any(i["kind"] == "image_refused" for i in report["items"])


def test_a_story_an_older_conversion_wrote_updates_once_then_stays(
    runner, tmp_path, geolens, install, stories
):
    _, plan_file = _ready(tmp_path, install)
    _run(runner, plan_file)
    # The digest an earlier CLI's conversion recorded differs from today's.
    state = _state(plan_file)
    state["items"][C2]["story"]["digest"] = "0" * 64
    (plan_file.parent / "arcgis-migration-state.json").write_text(json.dumps(state))
    revision = stories.only()["revision"]

    result, payload = _run(runner, plan_file)

    assert result.exit_code == 0, result.output
    assert stories.only()["revision"] == revision + 1

    result, payload = _run(runner, plan_file)

    assert result.exit_code == 0, result.output
    assert stories.only()["revision"] == revision + 1
    assert payload["not_up_to_date"] == {}


def test_a_lost_create_past_one_search_page_makes_no_second_story(
    runner, tmp_path, geolens, install, stories
):
    _, plan_file = _ready(tmp_path, install)
    planned = next(
        i for i in json.loads(plan_file.read_text())["items"] if i["id"] == C2
    )
    title = planned["target"]["title"] or planned["title"]
    for _ in range(200):
        status, body = stories.create(
            SimpleNamespace(json=lambda: {"title": title, "summary": None})
        )
        stories.stories[body["id"]]["created_at"] = "2020-01-01T00:00:00+00:00"
    create = _lose_the_create(geolens, stories)
    _run(runner, plan_file)
    geolens.routes["POST /stories/"] = create
    lost = list(stories.stories)[-1]
    stories.change(lost, summary="Written by the owner")

    result, payload = _run(runner, plan_file)

    assert len(stories.stories) == 201
    assert result.exit_code == 1, result.output
    assert "201 of your stories" in payload["not_up_to_date"][C2][0]


def test_a_map_caption_written_as_markdown_stays_literal():
    sync = object.__new__(_Sync)
    sync.link = lambda item_id: f"https://gl.test/maps/{item_id}"
    block = Block("b1", "map", text="Zone *A* [1]", item_id=MAP1_ITEM)

    def text(scene):
        return sync._block(block, scene, lambda sha: None)["config"]["text"]

    assert text({"map_id": MAP2}) == "*Zone \\*A\\* \\[1\\]*"
    assert text(None).startswith("[Map: Zone \\*A\\* \\[1\\]](https://gl.test/")
