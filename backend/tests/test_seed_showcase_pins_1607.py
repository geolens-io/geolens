"""The showcase content geolens-examples addresses by id stays put.

The examples repo hardcodes demo fixtures: `ci/fixtures.json` names the
meteorites dataset (viewport paging, the vector-tile handoff, a search phrase)
and the Restless Earth share token, and the gallery in `index.html` deep-links
three showcase maps by UUID. None of that is visible from inside this repo -
the only signal today is the examples' own preflight going red after the fact.

So the seeder pins them, and these tests hold the pin in place:

* the pin tuples still name what the examples load;
* `_keep_existing_map` decides the same way for every builder;
* EVERY builder's exists-check goes through that one function, so a builder
  added later cannot re-invent the bare `not force and _map_exists(...)` shape
  and quietly drop a pinned map's uuid on the floor;
* `--prune-userdata`'s classifier hard-keeps a pinned map whoever owns it;
* `--prune` refuses to delete a pinned name even if one is added to a RETIRED_*
  list, which the tests force rather than wait for.

Pure static analysis plus one fake-API unit - no database, no HTTP, no docker.
"""

from __future__ import annotations

import ast
import importlib.util
import re
import subprocess
import sys

import httpx
import pytest

from tests.repo_paths import repo_root

SCRIPT_PATH = repo_root(__file__) / "scripts" / "seed-showcase.py"


def _load_seeder():
    """Import scripts/seed-showcase.py as a module without running main().

    The filename is not an identifier (hyphen), so the plain `from scripts.X
    import ...` other seeder tests use is unavailable here. main() is guarded
    by __main__, so exec_module only evaluates constants and defs.
    """
    spec = importlib.util.spec_from_file_location("seed_showcase_1607", SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


seeder = _load_seeder()
SOURCE = SCRIPT_PATH.read_text(encoding="utf-8")


# --- the pin lists themselves -------------------------------------------------


def test_pinned_dataset_titles_name_every_externally_referenced_dataset():
    assert seeder.PINNED_DATASET_TITLES == (
        "NYC Subway Lines (MTA)",
        "NYC Subway Stations (MTA)",
        # The Manhattan map's building layer, drawn by the examples from
        # its saved style (data.manhattan_building_heights).
        "Manhattan Building Heights",
        "swissALTI3D Matterhorn DEM (2m mosaic)",
        # geolens-examples ci/fixtures.json -> fixtures.meteorites
        "Meteorite Landings (Meteoritical Society)",
        # geolens-examples' sentinelNYHarbor fixture; the title embeds the
        # pinned scene id (build_sentinel2).
        f"Sentinel-2 TCI {seeder.PINNED_HARBOR_SCENE_ID}",
        seeder.COPC_TITLE,
        seeder.TILES3D_TITLE,
    )


def test_pinned_map_names_are_the_ones_the_examples_address_by_id():
    assert seeder.PINNED_MAP_NAMES == (
        # /m/NDuwpSJc3yx4Exic5Na48xO-8bpjWiaIofJefpjqfbU (embed/iframe.html)
        "Restless Earth",
        # the three the gallery deep-links by UUID from index.html
        "Manhattan: A Century of Skyline",
        "The Matterhorn in 3D",
        "New York From Orbit: Sentinel-2 by Reference",
        # the four dashboard maps the gallery links
        "Earthquake Dashboard: USGS M2.5+ Snapshot",
        "Manhattan Skyline Dashboard",
        "Cambridge Open Data: Land and Zoning in Numbers",
        "Cambridge Open Data: Street Tree Operations",
    )


def test_the_showcase_smoke_names_maps_the_seeder_describes():
    """The smoke skips on an unseeded stack, so CI never sees a stale name in it."""
    smoke = repo_root(__file__) / "e2e" / "showcase-smoke-shared.ts"
    lists = re.findall(
        r"SHOWCASE_MAP_NAMES = \[(.*?)\]", smoke.read_text(encoding="utf-8"), re.S
    )
    names = {m[1] for block in lists for m in re.findall(r"""(['"])(.+?)\1""", block)}

    assert len(lists) == 2 and names
    assert names <= set(seeder.MAP_DESCRIPTIONS)


def test_the_cambridge_dashboard_pins_match_the_cambridge_module():
    cambridge = seeder.cambridge
    assert cambridge is not None
    assert {cambridge.TREE_DASHBOARD, cambridge.LAND_DASHBOARD} <= set(
        seeder.PINNED_MAP_NAMES
    )


def test_pinned_story_titles_are_the_published_showcase_stories():
    assert seeder.PINNED_STORY_TITLES == (
        "A Century of Manhattan's Skyline",
        "New York, From Orbit to the Street Tree",
        "Where the Atlantic's Major Hurricanes Go",
        "Cambridge's Open Data in GeoLens",
    )
    assert seeder.cambridge.STORY_TITLE in seeder.PINNED_STORY_TITLES


def test_no_code_path_deletes_a_story():
    """A pinned story keeps its id only while nothing deletes the row."""
    cambridge_source = (SCRIPT_PATH.parent / "seed_showcase_cambridge.py").read_text(
        encoding="utf-8"
    )
    for source in (SOURCE, cambridge_source):
        assert "delete_story" not in source
        assert "/api/stories/{" not in "".join(
            line for line in source.splitlines() if "delete(" in line
        )


def test_every_pinned_story_is_found_by_title_before_it_is_created():
    cambridge_source = (SCRIPT_PATH.parent / "seed_showcase_cambridge.py").read_text(
        encoding="utf-8"
    )
    assert SOURCE.count("api.list_stories()") >= 3
    assert "api.list_stories()" in cambridge_source


def test_a_pinned_name_is_never_also_a_retired_one():
    """--prune deletes RETIRED_* by exact name; the two sets must not overlap."""
    assert set(seeder.PINNED_MAP_NAMES).isdisjoint(seeder.RETIRED_MAPS)
    assert set(seeder.PINNED_DATASET_TITLES).isdisjoint(seeder.RETIRED_DATASETS)


def test_a_pinned_map_is_never_reported_as_a_stray():
    assert set(seeder.PINNED_MAP_NAMES) <= seeder._showcase_map_names()


def test_the_pin_comment_points_at_the_examples_manifest():
    """Point 3 of #1607: the comment has to name the file to diff against."""
    assert "ci/fixtures.json" in SOURCE
    assert "index.html" in SOURCE


# --- the decision -------------------------------------------------------------

PINNED = "Restless Earth"
UNPINNED = "Hurricane Alley"


@pytest.mark.parametrize(
    ("name", "exists", "force", "force_pinned", "expected"),
    [
        # Nothing there: build it, pinned or not.
        (PINNED, False, False, False, False),
        (PINNED, False, True, False, False),
        (PINNED, False, True, True, False),
        (UNPINNED, False, False, False, False),
        # No --force: the long-standing skip, unchanged.
        (PINNED, True, False, False, True),
        (UNPINNED, True, False, False, True),
        # --force: recreate, EXCEPT a pinned name.
        (UNPINNED, True, True, False, False),
        (PINNED, True, True, False, True),
        # --force-pinned lifts the pin, and only the pin.
        (PINNED, True, True, True, False),
        (UNPINNED, True, True, True, False),
    ],
)
def test_keep_existing_map_truth_table(name, exists, force, force_pinned, expected):
    assert seeder._keep_existing_map(name, exists, force, force_pinned) is expected


def test_force_pinned_alone_does_not_lift_the_pin_without_force():
    """--force-pinned is a modifier: with no --force there is nothing to lift."""
    assert seeder._keep_existing_map(PINNED, True, False, True) is True


def test_the_kept_message_names_the_override_flag(capsys):
    seeder._announce_kept_map(PINNED, force=True)
    out = capsys.readouterr().out
    assert "[pinned]" in out
    assert "--force-pinned" in out

    seeder._announce_kept_map(PINNED, force=False)
    assert "[skip]" in capsys.readouterr().out


# --- the structural guard -----------------------------------------------------


def _unguarded_map_exists_calls(source: str) -> list[int]:
    """Line numbers of `_map_exists(...)` calls not wrapped by the pin helper.

    AST rather than grep so a mention in a comment or docstring cannot pass
    for a call site, and so `def _map_exists(` is not mistaken for one.
    """
    tree = ast.parse(source)

    def _is_call_to(node: ast.AST, fname: str) -> bool:
        return (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == fname
        )

    guarded: set[int] = set()
    for node in ast.walk(tree):
        if _is_call_to(node, "_keep_existing_map"):
            for arg in [*node.args, *(kw.value for kw in node.keywords)]:
                guarded.add(id(arg))

    return sorted(
        node.lineno
        for node in ast.walk(tree)
        if _is_call_to(node, "_map_exists") and id(node) not in guarded
    )


def _guarded_map_exists_count(source: str) -> int:
    tree = ast.parse(source)
    total = sum(
        1
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_map_exists"
    )
    return total - len(_unguarded_map_exists_calls(source))


def test_every_builder_checks_existence_through_the_pin_helper():
    """A builder that spells the check itself cannot honour the pin."""
    unguarded = _unguarded_map_exists_calls(SOURCE)
    assert unguarded == [], (
        f"seed-showcase.py lines {unguarded} call _map_exists() outside "
        "_keep_existing_map(); route the check through the helper so the "
        "pinned maps in PINNED_MAP_NAMES survive --force (see #1607)"
    )


def test_the_guard_is_not_vacuous():
    """Every map builder must route its existing-map decision through the pin helper."""
    tree = ast.parse(SOURCE)
    guarded_builders = {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef)
        and node.name.startswith("build_")
        and any(
            isinstance(call, ast.Call)
            and isinstance(call.func, ast.Name)
            and call.func.id == "_keep_existing_map"
            for call in ast.walk(node)
        )
    }
    assert len(guarded_builders) >= 8


def test_the_guard_catches_the_old_bare_shape():
    """Counterfactual: the shape every builder used before #1607 is flagged."""
    before = """
def build_something(api, force=False):
    name = "Restless Earth"
    if not force and _map_exists(api, name):
        print("skip")
        return "(skipped)"
"""
    assert _unguarded_map_exists_calls(before) == [4]
    assert _guarded_map_exists_count(before) == 0


def test_the_guard_accepts_the_new_shape():
    after = """
def build_something(api, force=False, force_pinned=False):
    name = "Restless Earth"
    if _keep_existing_map(name, _map_exists(api, name), force, force_pinned):
        _announce_kept_map(name, force)
        return "(skipped)"
"""
    assert _unguarded_map_exists_calls(after) == []
    assert _guarded_map_exists_count(after) == 1


def _function_node(source: str, name: str) -> ast.FunctionDef:
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise AssertionError(f"{name} not found in seed-showcase.py")


def test_the_force_delete_path_rechecks_the_pin():
    """build_sentinel2's --force branch deletes map rows by id.

    Its early return already covers the pinned name, but the delete loop in
    _clear_stale_sentinel is where the uuid the gallery links actually dies,
    so the decision is re-asked there: one call for the early return, one at
    the delete.
    """

    def calls(function: str, callee: str) -> int:
        return sum(
            1
            for node in ast.walk(_function_node(SOURCE, function))
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == callee
        )

    assert calls("build_sentinel2", "_keep_existing_map") >= 1
    assert calls("build_sentinel2", "_clear_stale_sentinel") == 1
    assert calls("_clear_stale_sentinel", "_keep_existing_map") >= 1


# --- --prune-userdata ---------------------------------------------------------


class _FakeApi:
    """Just the surface _classify_userdata reads."""

    username = "admin"
    user_id = "u-admin"

    def __init__(self, maps, datasets):
        self._maps = maps
        self._datasets = datasets

    def list_all_maps(self):
        return self._maps

    def list_all_datasets(self):
        return self._datasets


def _classify(maps, datasets):
    api = _FakeApi(maps, datasets)
    known = seeder._showcase_map_names()
    titles = seeder._showcase_dataset_titles()
    return seeder._classify_userdata(
        api,
        known,
        lambda title: (
            title in titles or title.startswith(seeder._SHOWCASE_TITLE_PREFIXES)
        ),
    )


def test_prune_userdata_hard_keeps_a_pinned_map_whoever_owns_it():
    buckets = _classify(
        [
            {"id": "m1", "name": PINNED, "created_by_username": "admin"},
            {
                "id": "m2",
                "name": "Manhattan: A Century of Skyline",
                "created_by_username": "visitor",
            },
            {"id": "m3", "name": "A visitor's map", "created_by_username": "visitor"},
        ],
        [],
    )
    assert [m["id"] for m in buckets["pinned_maps"]] == ["m1"]
    assert [m["id"] for m in buckets["pinned_map_impostors"]] == ["m2"]
    # The delete set is the only bucket that matters for safety.
    assert [m["id"] for m in buckets["foreign_maps"]] == ["m3"]


def test_prune_userdata_keeps_a_pinned_map_still_under_its_old_name():
    old = "Manhattan - A Century of Skyline"
    buckets = _classify(
        [
            {"id": "m1", "name": old, "created_by_username": "admin"},
            {"id": "m2", "name": old, "created_by_username": "other-admin"},
        ],
        [],
    )
    assert [m["id"] for m in buckets["pinned_maps"]] == ["m1"]
    assert [m["id"] for m in buckets["pinned_map_impostors"]] == ["m2"]
    assert buckets["foreign_maps"] == []


def test_prune_userdata_keeps_the_dashboard_maps_even_under_a_legacy_name():
    names = [
        seeder.DASHBOARD_MAP,
        seeder.SKYLINE_DASHBOARD_MAP,
        "Cambridge Open Data: Street Tree Operations",
        "Earthquake Dashboard - USGS M2.5+ Snapshot",
    ]
    buckets = _classify(
        [
            {"id": f"m{i}", "name": n, "created_by_username": "admin"}
            for i, n in enumerate(names)
        ],
        [],
    )
    assert len(buckets["pinned_maps"]) == len(names)
    assert buckets["stray_maps"] == []


def test_prune_userdata_keeps_the_meteorites_dataset():
    buckets = _classify(
        [],
        [
            {
                "id": "d1",
                "title": "Meteorite Landings (Meteoritical Society)",
                "created_by": "u-admin",
            },
            {"id": "d2", "title": "A visitor's upload", "created_by": "u-visitor"},
        ],
    )
    assert [d["id"] for d in buckets["pinned"]] == ["d1"]
    assert [d["id"] for d in buckets["foreign_datasets"]] == ["d2"]


def test_prune_userdata_keeps_the_manhattan_buildings_dataset():
    """The buildings layer is pinned like the subway layers beside it.

    Whoever owns the row: the seeder's copy lands in the pinned bucket, a
    copy under a different account is kept too and reported apart, and
    neither reaches the foreign delete set.
    """
    buckets = _classify(
        [],
        [
            {
                "id": "d-buildings",
                "title": seeder.SKYLINE_BUILDINGS_TITLE,
                "created_by": "u-admin",
            },
            {
                "id": "d-buildings-other",
                "title": seeder.SKYLINE_BUILDINGS_TITLE,
                "created_by": "u-other",
            },
            {
                "id": "d-visitor",
                "title": "A visitor's upload",
                "created_by": "u-visitor",
            },
        ],
    )
    assert [d["id"] for d in buckets["pinned"]] == ["d-buildings"]
    assert [d["id"] for d in buckets["pinned_impostors"]] == ["d-buildings-other"]
    assert [d["id"] for d in buckets["foreign_datasets"]] == ["d-visitor"]


def test_the_prune_report_labels_pinned_maps_as_pinned(capsys):
    seeder._report_pinned_maps(
        [{"name": PINNED}],
        [{"name": "The Matterhorn in 3D", "created_by_username": "visitor"}],
    )
    out = capsys.readouterr().out
    assert "externally pinned maps, hard-kept: 1" in out
    assert PINNED in out
    assert "visitor" in out


# --- the CLI ------------------------------------------------------------------


def _run(*args) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT_PATH), *args],
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_help_lists_the_override_flag():
    result = _run("--help")
    assert result.returncode == 0
    assert "--force-pinned" in result.stdout


def test_help_names_the_sentinel_exception_under_force_pinned():
    """--force-pinned does not cost the same on all four pinned maps.

    For Restless Earth, Manhattan and the Matterhorn the builder creates a
    fresh row and the old one survives with its id. build_sentinel2 runs its
    stale-map loop first, which deletes every row under the name AND their
    share links, so there the override really does destroy the uuid the
    examples link. An operator reads the help, not the source, so the help has
    to carry the exception.
    """
    result = _run("--help")
    assert result.returncode == 0
    # argparse hard-wraps to the terminal width; compare on normalised text.
    text = " ".join(result.stdout.split())
    assert "--force-pinned" in text
    assert "New York From Orbit" in text
    assert "deletes the existing row(s) and their share links" in text
    assert "For the other three" in text


def test_force_pinned_without_force_is_refused():
    """Refused before login, so this never touches a server."""
    result = _run("--force-pinned", "--password", "unused")
    assert result.returncode == 2
    assert "--force-pinned is only meaningful with --force" in result.stderr


# --- --prune ------------------------------------------------------------------


class _PruneApi:
    """Records what prune() would delete instead of deleting it."""

    def __init__(self, maps, datasets):
        self._maps = maps
        self._datasets = datasets
        self.deleted_maps = []
        self.deleted_datasets = []

    def list_maps(self):
        return self._maps

    def list_own_datasets(self):
        return self._datasets

    def collections_by_name(self):
        return {}

    def delete_map(self, map_id):
        self.deleted_maps.append(map_id)

    def delete_dataset(self, dataset_id, title):
        self.deleted_datasets.append(title)


def test_prune_keeps_a_pinned_name_that_also_appears_in_a_retired_list(monkeypatch):
    """The two lists are meant to be disjoint; prune must not rely on that.

    RETIRED_* is a plain list of names a future edit could collide with, and
    prune deletes by name. So the collision is forced here rather than waiting
    for someone to make it for real.
    """
    retired_map = "World Airports"
    retired_dataset = "World Rivers - Casing"
    assert retired_map in seeder.RETIRED_MAPS
    assert retired_dataset in seeder.RETIRED_DATASETS

    monkeypatch.setattr(seeder, "RETIRED_MAPS", [retired_map, PINNED])
    monkeypatch.setattr(
        seeder,
        "RETIRED_DATASETS",
        [retired_dataset, "Meteorite Landings (Meteoritical Society)"],
    )
    monkeypatch.setattr(seeder, "RETIRED_COLLECTIONS", [])

    api = _PruneApi(
        {retired_map: "m-retired", PINNED: "m-pinned"},
        [
            {"id": "d-retired", "title": retired_dataset},
            {
                "id": "d-pinned",
                "title": "Meteorite Landings (Meteoritical Society)",
            },
        ],
    )
    seeder.prune(api)

    assert api.deleted_maps == ["m-retired"]
    assert api.deleted_datasets == [retired_dataset]


def test_prune_keeps_the_manhattan_buildings_dataset(monkeypatch):
    """--prune must not delete the buildings layer, even if a future edit
    adds its title to RETIRED_DATASETS by mistake."""
    retired_dataset = "World Rivers - Casing"
    assert retired_dataset in seeder.RETIRED_DATASETS

    monkeypatch.setattr(
        seeder,
        "RETIRED_DATASETS",
        [retired_dataset, seeder.SKYLINE_BUILDINGS_TITLE],
    )
    monkeypatch.setattr(seeder, "RETIRED_MAPS", [])
    monkeypatch.setattr(seeder, "RETIRED_COLLECTIONS", [])

    api = _PruneApi(
        {},
        [
            {"id": "d-retired", "title": retired_dataset},
            {"id": "d-buildings", "title": seeder.SKYLINE_BUILDINGS_TITLE},
        ],
    )
    seeder.prune(api)

    assert api.deleted_datasets == [retired_dataset]


# --- the Sentinel in-place repair (#1607) ---------------------------


class _LayerApi:
    """Just the surface _replace_map_layers touches, with a call log."""

    def __init__(self, layers):
        self._layers = list(layers)
        self.deleted = []
        self.added = []
        self.deleted_maps = []

    def get_map(self, map_id):
        return {"id": map_id, "layers": self._layers}

    def delete_layer(self, map_id, layer_id):
        self.deleted.append(layer_id)

    def add_layer(self, map_id, body):
        self.added.append(body)

    def delete_map(self, map_id):  # pragma: no cover - must never be called
        self.deleted_maps.append(map_id)


def test_replace_map_layers_swaps_the_stack_and_keeps_the_row():
    api = _LayerApi([{"id": "l-old-1"}, {"id": "l-old-2"}])
    fresh = [
        {"dataset_id": "d1", "sort_order": 0},
        {"dataset_id": "d2", "sort_order": 1},
    ]

    added = seeder._replace_map_layers(api, "m-pinned", fresh)

    assert added == 2
    assert api.deleted == ["l-old-1", "l-old-2"]
    assert api.added == fresh
    # The whole point: the map row is never touched, so its uuid and its share
    # tokens survive the repair.
    assert api.deleted_maps == []


def test_replace_map_layers_handles_a_map_whose_layers_already_cascaded():
    """Deleting the scene datasets takes their layers with them.

    MapLayer.dataset_id is ON DELETE CASCADE, so by the time the repair gets
    here the stack is usually already empty. The delete pass exists for the
    layers that did NOT cascade - a scene kept because another map shares it.
    """
    api = _LayerApi([])
    assert seeder._replace_map_layers(api, "m-pinned", [{"dataset_id": "d1"}]) == 1
    assert api.deleted == []
    assert api.added == [{"dataset_id": "d1"}]


# --- every retained duplicate is rebound (#1607) --------------------


class _MultiRowApi:
    """A fake holding several same-named rows, each with its own layer stack."""

    def __init__(self, rows):
        self._rows = {rid: list(layers) for rid, layers in rows.items()}
        self.added = {rid: [] for rid in rows}
        self.deleted_layers = {rid: [] for rid in rows}
        self.views = {}
        self.deleted_maps = []

    def get_map(self, map_id):
        return {"id": map_id, "layers": self._rows[map_id]}

    def delete_layer(self, map_id, layer_id):
        self.deleted_layers[map_id].append(layer_id)

    def add_layer(self, map_id, body):
        self.added[map_id].append(body)

    def set_view(self, map_id, **fields):
        self.views[map_id] = fields

    def visibility_check(self, map_id):
        return {"has_non_public": False}

    def delete_map(self, map_id):  # pragma: no cover - must never be called
        self.deleted_maps.append(map_id)


@pytest.mark.parametrize(
    ("newest", "retained", "expected"),
    [
        # The ordinary case: one row, resolved and retained, rebound once.
        ("m-new", ["m-new"], ["m-new"]),
        # Duplicates an older --force stacked up: all of them, primary first.
        ("m-new", ["m-new", "m-old"], ["m-new", "m-old"]),
        ("m-new", ["m-old", "m-new"], ["m-new", "m-old"]),
        # The row vanished during the STAC window: nothing to rebind, and the
        # builder falls through to create_map.
        (None, [], []),
        # --force-pinned deleted them all; the fresh row is not retained.
        (None, [], []),
        # Retained but no longer resolvable by name (renamed underneath us):
        # still rebound, because it still holds the uuid.
        (None, ["m-old"], ["m-old"]),
    ],
)
def test_rows_to_rebind(newest, retained, expected):
    assert seeder._rows_to_rebind(newest, retained) == expected


def test_every_retained_duplicate_is_rebound_and_none_is_deleted():
    """The earlier hole: the scene delete cascades EVERY retained row's layers away.

    Rebinding only the primary would leave the other rows holding their uuids
    with no layers at all - an empty map behind a link the examples may use,
    which is worse than the stale map the pin exists to avoid.
    """
    api = _MultiRowApi({"m-new": [{"id": "l-new-1"}], "m-old": [{"id": "l-old-1"}]})
    layers = [{"dataset_id": "d1", "sort_order": 0}, {"dataset_id": "d2"}]

    primary = seeder._rebind_pinned_rows(
        api, ["m-new", "m-old"], "New York From Orbit", layers, {"visibility": "public"}
    )

    assert primary == "m-new"
    for row in ("m-new", "m-old"):
        assert api.added[row] == layers, f"{row} did not get the fresh stack"
        assert api.deleted_layers[row], f"{row} kept its old layers"
        assert api.views[row] == {"visibility": "public"}, f"{row} missed set_view"
    assert api.deleted_maps == []


def test_rebinding_reports_each_duplicate(capsys):
    api = _MultiRowApi({"m-new": [], "m-old": []})
    seeder._rebind_pinned_rows(api, ["m-new", "m-old"], "n", [], {})
    out = capsys.readouterr().out
    # The primary's line is the builder's "-> map"; only the extras announce
    # themselves here, or a single-row repair would print a confusing echo.
    assert "also rebound duplicate row m-old" in out
    assert "m-new" not in out


def test_sentinel2_does_not_return_on_a_pinned_keep():
    """The pinned keep must not short-circuit the repair.

    Every other builder returns straight out of the `_keep_existing_map` block.
    build_sentinel2 has to fall through it, or `--only sentinel2 --force` -- the
    documented repair for instances seeded before item_href -- is reachable
    only via --force-pinned, which mints the new uuid the examples must not get.
    """
    body = _function_node(SOURCE, "build_sentinel2")
    guard = next(
        node
        for node in ast.walk(body)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_keep_existing_map"
        and any(
            isinstance(a, ast.Call)
            and isinstance(a.func, ast.Name)
            and a.func.id == "_map_exists"
            for a in node.args
        )
    )
    # The decision is bound to a name rather than used as a bare `if` test:
    # the repair path needs it again further down to pick reuse over create.
    assert isinstance(guard, ast.Call)
    bindings = [
        n
        for n in ast.walk(body)
        if isinstance(n, ast.Assign)
        and any(
            isinstance(t, ast.Name) and t.id == "keep_pinned_row" for t in n.targets
        )
    ]
    assert bindings, "build_sentinel2 must keep the pin decision, not return on it"

    # And it must reuse the rows: the retained-row list feeds the rebind.
    called = {
        n.func.id
        for n in ast.walk(body)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
    }
    assert "_rows_to_rebind" in called
    assert "_rebind_pinned_rows" in called


def _callers_of(fname: str) -> set[str]:
    return {
        node.name
        for node in ast.walk(ast.parse(SOURCE))
        if isinstance(node, ast.FunctionDef)
        and any(
            isinstance(c, ast.Call)
            and isinstance(c.func, ast.Name)
            and c.func.id == fname
            for c in ast.walk(node)
        )
    }


def test_only_sentinel2_replaces_layers_in_place():
    """No other builder rebinds a stack; they create their maps outright.

    The rebind goes through _rebind_pinned_rows so that EVERY retained row is
    rebound, not just the primary - a builder reaching _replace_map_layers
    directly would be back to rebinding one row.
    """
    assert _callers_of("_replace_map_layers") == {"_rebind_pinned_rows"}
    assert _callers_of("_rebind_pinned_rows") == {"build_sentinel2"}


# --- the outcome main() reports (#1607) -----------------------------


def test_a_pinned_keep_returns_a_distinct_marker():
    assert seeder._announce_kept_map(PINNED, force=True) == "(pinned)"
    assert seeder._announce_kept_map(PINNED, force=False) == "(skipped)"


def test_the_pinned_outcome_line_does_not_tell_you_to_use_force():
    """--force is what already ran and declined; saying "use --force" is wrong."""
    line = seeder._builder_outcome_line("sentinel2", "(pinned)")
    assert line is not None
    assert "--force-pinned" in line
    assert "use --force to recreate" not in line


def test_the_ordinary_skip_line_is_unchanged():
    line = seeder._builder_outcome_line("manhattan", "(skipped)")
    assert line == "  manhattan: already exists, skipped (use --force to recreate)"


def test_a_falsy_result_still_reports_as_skipped():
    assert seeder._builder_outcome_line("embed", None) is not None
    assert seeder._builder_outcome_line("embed", "") is not None


def test_a_map_id_reports_nothing_and_counts_as_built():
    assert seeder._builder_outcome_line("manhattan", "dcae16bd-40bd") is None
    # The two builders that return a sentinel of their own must keep counting
    # as built, exactly as they did before the marker was added.
    assert seeder._builder_outcome_line("catalog", "(catalog)") is None
    assert seeder._builder_outcome_line("collections", "(none)") is None


# --- the pinned-ids summary -----------------------------------------------------


class _SummaryApi:
    """Just the surface _print_pinned_summary reads."""

    def __init__(self, maps, datasets, share_tokens, stories=None):
        self._maps = maps
        self._datasets = datasets
        self._share_tokens = share_tokens
        self._stories = stories or {}

    def list_stories(self):
        return self._stories

    def list_maps(self):
        return self._maps

    def datasets_by_title(self):
        return self._datasets

    def map_share_token(self, map_id):
        return self._share_tokens.get(map_id)


def test_the_token_embedded_map_is_one_of_the_pinned_names():
    assert seeder.PINNED_MAP_EMBEDDED_BY_TOKEN in seeder.PINNED_MAP_NAMES


def test_pinned_summary_flags_only_the_token_embedded_map(capsys, monkeypatch):
    """The other pinned maps are deep-linked by id and normally have no link."""
    monkeypatch.setattr(
        seeder,
        "PINNED_MAP_NAMES",
        ("Restless Earth", "Manhattan: A Century of Skyline"),
    )
    monkeypatch.setattr(seeder, "PINNED_MAP_EMBEDDED_BY_TOKEN", "Restless Earth")
    monkeypatch.setattr(
        seeder, "PINNED_DATASET_TITLES", ("Meteorite Landings (Meteoritical Society)",)
    )
    api = _SummaryApi(
        maps={
            "Restless Earth": "m-restless",
            "Manhattan: A Century of Skyline": "m-manhattan",
        },
        datasets={},  # the pinned dataset is missing this run
        share_tokens={},  # neither map has an active link
    )
    monkeypatch.setattr(seeder.Api, "login", lambda *a, **k: api)

    seeder._print_pinned_summary("http://x", "admin", "pw")

    out = capsys.readouterr().out
    assert "m-restless" in out
    assert "'Restless Earth' has no active share link" in out
    assert "m-manhattan" in out
    assert out.count("no active share link") == 1
    assert "! dataset 'Meteorite Landings (Meteoritical Society)' not found" in out
    assert "gh api repos/geolens-io/geolens-examples/dispatches" in out


def test_pinned_summary_prints_story_ids_and_flags_a_missing_one(capsys, monkeypatch):
    monkeypatch.setattr(seeder, "PINNED_MAP_NAMES", ())
    monkeypatch.setattr(seeder, "PINNED_DATASET_TITLES", ())
    monkeypatch.setattr(seeder, "PINNED_STORY_TITLES", ("Found", "Missing"))
    api = _SummaryApi(maps={}, datasets={}, share_tokens={}, stories={"Found": "s-1"})
    monkeypatch.setattr(seeder.Api, "login", lambda *a, **k: api)

    seeder._print_pinned_summary("http://x", "admin", "pw")

    out = capsys.readouterr().out
    assert "story   Found: s-1" in out
    assert "! story 'Missing' not found this run" in out


class _StoriesDownApi(_SummaryApi):
    def list_stories(self):
        raise httpx.ConnectError("stories down")


def test_a_story_listing_failure_keeps_the_rest_of_the_summary(capsys, monkeypatch):
    monkeypatch.setattr(seeder, "PINNED_DATASET_TITLES", ("Pinned",))
    api = _StoriesDownApi(maps={}, datasets={"Pinned": "d-1"}, share_tokens={})
    monkeypatch.setattr(seeder.Api, "login", lambda *a, **k: api)

    seeder._print_pinned_summary("http://x", "admin", "pw")

    out = capsys.readouterr().out
    assert "! stories not listed: stories down" in out
    assert "dataset Pinned: d-1" in out
    assert "gh api repos/geolens-io/geolens-examples/dispatches" in out


def test_pinned_summary_never_prints_the_share_token_itself(capsys, monkeypatch):
    """Keep this even though the real endpoint returns only a token hint."""
    monkeypatch.setattr(seeder, "PINNED_MAP_NAMES", ("Restless Earth",))
    monkeypatch.setattr(seeder, "PINNED_MAP_EMBEDDED_BY_TOKEN", "Restless Earth")
    monkeypatch.setattr(seeder, "PINNED_DATASET_TITLES", ())
    api = _SummaryApi(
        maps={"Restless Earth": "m-restless"},
        datasets={},
        share_tokens={
            "m-restless": {"token": "SECRET-DO-NOT-PRINT", "is_active": True}
        },
    )
    monkeypatch.setattr(seeder.Api, "login", lambda *a, **k: api)

    seeder._print_pinned_summary("http://x", "admin", "pw")

    out = capsys.readouterr().out
    assert "no active share link" not in out
    assert "SECRET-DO-NOT-PRINT" not in out


class _ExpiredLoginApi:
    """list_maps() 401s, as it would on a token that expired mid-seed."""

    def list_maps(self):
        request = httpx.Request("GET", "http://x/api/maps")
        raise httpx.HTTPStatusError(
            "401", request=request, response=httpx.Response(401, request=request)
        )


def test_pinned_summary_is_best_effort_on_an_http_failure(capsys, monkeypatch):
    """A stale token or network hiccup here must not fail an otherwise-good seed."""
    monkeypatch.setattr(seeder.Api, "login", lambda *a, **k: _ExpiredLoginApi())

    seeder._print_pinned_summary("http://x", "admin", "pw")

    assert "skipped" in capsys.readouterr().out.lower()


# --- the pinned Sentinel-2 harbor scene ---------------------------------------


class _FakeStacResponse:
    def __init__(self, features: list[dict]):
        self._features = features

    def raise_for_status(self):
        pass

    def json(self):
        return {"features": self._features}


def _fake_sentinel_feature(item_id: str, *, datetime: str) -> dict:
    return {
        "id": item_id,
        "collection": "sentinel-2-c1-l2a",
        "properties": {"datetime": datetime, "proj:code": "EPSG:32618"},
        "assets": {"visual": {"href": f"https://example.test/{item_id}.tif"}},
        "links": [{"rel": "self", "href": f"https://example.test/items/{item_id}"}],
        "bbox": [-74.0, 40.7, -73.9, 40.8],
    }


def test_sentinel2_pins_t18twl_even_when_a_newer_scene_comes_first(monkeypatch):
    """The newest-per-tile search never displaces the pinned harbor scene."""
    newer = _fake_sentinel_feature(
        "S2A_T18TWL_20260915T155705_L2A", datetime="2026-09-15T15:57:05Z"
    )
    pinned = _fake_sentinel_feature(
        seeder.PINNED_HARBOR_SCENE_ID, datetime="2026-08-29T15:57:05Z"
    )

    def fake_post(url, *, json, timeout):
        if "ids" in json:
            matched = json["ids"] == [seeder.PINNED_HARBOR_SCENE_ID]
            return _FakeStacResponse([pinned] if matched else [])
        return _FakeStacResponse([newer])

    monkeypatch.setattr(seeder.httpx, "post", fake_post)

    items = seeder._sentinel2_items()

    ids = [it["id"] for it in items]
    assert seeder.PINNED_HARBOR_SCENE_ID in ids
    assert "S2A_T18TWL_20260915T155705_L2A" not in ids


def test_sentinel2_raises_when_the_pinned_scene_is_missing(monkeypatch):
    """A search that cannot find the pinned item fails loudly, not silently."""
    other = _fake_sentinel_feature(
        "S2A_T19TCH_20260829T155705_L2A", datetime="2026-08-29T15:57:05Z"
    )

    def fake_post(url, *, json, timeout):
        if "ids" in json:
            return _FakeStacResponse([])
        return _FakeStacResponse([other])

    monkeypatch.setattr(seeder.httpx, "post", fake_post)

    with pytest.raises(RuntimeError, match="pinned Sentinel-2 scene"):
        seeder._sentinel2_items()


def test_sentinel2_raises_on_an_empty_aoi_search_even_with_a_pinned_hit(monkeypatch):
    """A dead AOI search fails loudly even though the pinned lookup succeeds.

    Otherwise every OTHER MGRS tile silently drops out and --force rebinds
    the map to the one pinned tile alone.
    """
    pinned = _fake_sentinel_feature(
        seeder.PINNED_HARBOR_SCENE_ID, datetime="2026-08-29T15:57:05Z"
    )

    def fake_post(url, *, json, timeout):
        if "ids" in json:
            return _FakeStacResponse([pinned])
        return _FakeStacResponse([])

    monkeypatch.setattr(seeder.httpx, "post", fake_post)

    with pytest.raises(RuntimeError, match="no low-cloud Sentinel-2 TCI items"):
        seeder._sentinel2_items()


class _SentinelImportApi:
    """Just the surface build_sentinel2 reads for a fresh, non-repair build."""

    def list_maps(self) -> dict[str, str]:
        return {}

    def stac_import(self, url, items, visibility="public"):
        return [
            {
                "item_id": "S2A_T19TCH_20260829T155705_L2A",
                "dataset_id": "other-ds-id",
                "status": "created",
            },
            {"item_id": seeder.PINNED_HARBOR_SCENE_ID, "status": "skipped"},
        ]

    def datasets_by_title(self) -> dict[str, str]:
        return {}


def test_sentinel2_raises_when_the_pinned_scene_does_not_resolve(monkeypatch):
    """A pinned scene the import skips and cannot resolve by href or title fails loudly.

    Every other scene resolving is not enough: without this check the map
    still builds, silently missing the one scene geolens-examples pins.
    """
    other = _fake_sentinel_feature(
        "S2A_T19TCH_20260829T155705_L2A", datetime="2026-08-29T15:57:05Z"
    )
    pinned = _fake_sentinel_feature(
        seeder.PINNED_HARBOR_SCENE_ID, datetime="2026-08-29T15:57:05Z"
    )

    def fake_post(url, *, json, timeout):
        if "ids" in json:
            return _FakeStacResponse([pinned])
        return _FakeStacResponse([other])

    monkeypatch.setattr(seeder.httpx, "post", fake_post)

    with pytest.raises(RuntimeError, match=seeder.PINNED_HARBOR_SCENE_ID):
        seeder.build_sentinel2(_SentinelImportApi())


class _SentinelTitleMismatchApi(_SentinelImportApi):
    """A same-titled dataset resolves, but its origin names another scene."""

    def datasets_by_title(self) -> dict[str, str]:
        return {f"Sentinel-2 TCI {seeder.PINNED_HARBOR_SCENE_ID}": "wrong-ds-id"}

    def get_dataset(self, dataset_id: str) -> dict:
        return {
            "origin_ref": {
                "item_id": "S2A_T99XYZ_20260101T000000_L2A",
                "asset_href": "https://example.test/unrelated.tif",
            }
        }


def test_sentinel2_raises_when_a_title_match_answers_for_another_scene(monkeypatch):
    """A same-titled row whose origin names a different scene is rejected.

    A title alone is not proof of origin; accepting it would layer the
    wrong imagery onto the pinned tile.
    """
    other = _fake_sentinel_feature(
        "S2A_T19TCH_20260829T155705_L2A", datetime="2026-08-29T15:57:05Z"
    )
    pinned = _fake_sentinel_feature(
        seeder.PINNED_HARBOR_SCENE_ID, datetime="2026-08-29T15:57:05Z"
    )

    def fake_post(url, *, json, timeout):
        if "ids" in json:
            return _FakeStacResponse([pinned])
        return _FakeStacResponse([other])

    monkeypatch.setattr(seeder.httpx, "post", fake_post)

    with pytest.raises(RuntimeError, match=seeder.PINNED_HARBOR_SCENE_ID):
        seeder.build_sentinel2(_SentinelTitleMismatchApi())


class _SentinelResolvedImportApi:
    """A fresh build where the pinned scene resolves via a matching title
    fallback: enough of the surface to run build_sentinel2 to completion."""

    def __init__(self, origin_ref: dict):
        self._origin_ref = origin_ref
        self.added_layers: list[dict] = []

    def list_maps(self) -> dict[str, str]:
        return {}

    def stac_import(self, url, items, visibility="public"):
        return [
            {
                "item_id": "S2A_T19TCH_20260829T155705_L2A",
                "dataset_id": "other-ds-id",
                "status": "created",
            },
            {"item_id": seeder.PINNED_HARBOR_SCENE_ID, "status": "skipped"},
        ]

    def datasets_by_title(self) -> dict[str, str]:
        return {f"Sentinel-2 TCI {seeder.PINNED_HARBOR_SCENE_ID}": "pinned-ds-id"}

    def get_dataset(self, dataset_id: str) -> dict:
        return {"origin_ref": self._origin_ref}

    def create_map(self, name: str, description: str) -> str:
        return "new-map-id"

    def get_map(self, map_id: str) -> dict:
        return {"layers": []}

    def delete_layer(self, map_id: str, layer_id: str) -> None:
        pass

    def add_layer(self, map_id: str, body: dict) -> dict:
        self.added_layers.append(body)
        return body

    def set_view(self, map_id: str, **fields) -> None:
        pass

    def visibility_check(self, map_id: str) -> dict:
        return {}


@pytest.mark.parametrize(
    "origin_ref",
    [
        {"item_id": seeder.PINNED_HARBOR_SCENE_ID},
        {"asset_href": f"https://example.test/{seeder.PINNED_HARBOR_SCENE_ID}.tif"},
    ],
    ids=["item_id", "asset_href"],
)
def test_sentinel2_accepts_a_title_match_whose_origin_names_the_pinned_scene(
    monkeypatch, origin_ref
):
    """A same-titled row is accepted once its origin actually names the pin.

    Matching on either origin_ref.item_id or the asset href is enough; the
    build then carries on to create the map with both scenes layered.
    """
    other = _fake_sentinel_feature(
        "S2A_T19TCH_20260829T155705_L2A", datetime="2026-08-29T15:57:05Z"
    )
    pinned = _fake_sentinel_feature(
        seeder.PINNED_HARBOR_SCENE_ID, datetime="2026-08-29T15:57:05Z"
    )

    def fake_post(url, *, json, timeout):
        if "ids" in json:
            return _FakeStacResponse([pinned])
        return _FakeStacResponse([other])

    monkeypatch.setattr(seeder.httpx, "post", fake_post)
    api = _SentinelResolvedImportApi(origin_ref)

    map_id = seeder.build_sentinel2(api)

    assert map_id == "new-map-id"
    assert {layer["dataset_id"] for layer in api.added_layers} == {
        "other-ds-id",
        "pinned-ds-id",
    }


def test_sentinel2_layers_on_one_date_are_named_by_where_they_lie(monkeypatch):
    """Two tiles imaged on the same pass must not share a layer name, and a New
    York tile is named by where it lies rather than by its MGRS code."""
    other = _fake_sentinel_feature(
        "S2A_T19TCH_20260829T155705_L2A", datetime="2026-08-29T15:57:05Z"
    )
    pinned = _fake_sentinel_feature(
        seeder.PINNED_HARBOR_SCENE_ID, datetime="2026-08-29T15:57:05Z"
    )

    def fake_post(url, *, json, timeout):
        if "ids" in json:
            return _FakeStacResponse([pinned])
        return _FakeStacResponse([other])

    monkeypatch.setattr(seeder.httpx, "post", fake_post)
    api = _SentinelResolvedImportApi({"item_id": seeder.PINNED_HARBOR_SCENE_ID})

    seeder.build_sentinel2(api)

    assert sorted(layer["display_name"] for layer in api.added_layers) == [
        "Sentinel-2 - 2026-08-29 (T19TCH)",
        "Sentinel-2 - 2026-08-29 (north-west)",
    ]


def test_manhattan_buildings_start_at_zoom_12():
    """Below z12 the building tiles are large and the footprints unreadable."""
    body = _function_node(SOURCE, "manhattan_buildings_layer")
    buildings = next(
        node
        for node in ast.walk(body)
        if isinstance(node, ast.Dict)
        and any(
            isinstance(k, ast.Constant)
            and k.value == "display_name"
            and isinstance(v, ast.Constant)
            and v.value == "Buildings (3D height, colored by era)"
            for k, v in zip(node.keys, node.values)
        )
    )
    layout = next(
        v
        for k, v in zip(buildings.keys, buildings.values)
        if isinstance(k, ast.Constant) and k.value == "layout"
    )
    assert ast.literal_eval(layout) == {"_minzoom": 12}


# --- the Sentinel force path and the shared-map delete refusal ----------------

SENTINEL = "New York From Orbit: Sentinel-2 by Reference"
PENDING = f"{SENTINEL} - scenes pending delete"


def _http_error(status: int, body: dict) -> httpx.HTTPStatusError:
    request = httpx.Request("DELETE", "http://x/api/datasets/d")
    response = httpx.Response(status, json=body, request=request)
    return httpx.HTTPStatusError(str(status), request=request, response=response)


class _ForceServer:
    """A catalog that refuses a dataset delete while its owner's shared map
    shows it and cascades the layers otherwise, like the API."""

    username = "seeder"

    def __init__(self, scenes, maps, refusals=None):
        self.datasets = dict(scenes)
        # map id -> {"name", "visibility", "layers": [{"id", "dataset_id", ...}]}
        self.maps = maps
        self._refusals = dict(refusals or {})
        self._fail = None
        self.calls = []
        self._next = 0

    def fail_once(self, kind, arg, skip=0):
        """Answer 503 to the call after the first *skip* matching ones."""
        self._fail = [kind, arg, skip]

    def _maybe_fail(self, kind, arg):
        if self._fail and self._fail[:2] == [kind, arg]:
            if self._fail[2]:
                self._fail[2] -= 1
                return
            self._fail = None
            raise _http_error(503, {"detail": "unavailable"})

    def list_all_maps(self):
        return [
            {"id": m, "name": v["name"], "created_by_username": self.username}
            for m, v in self.maps.items()
        ]

    def list_own_datasets(self):
        return [{"id": d, "title": t} for d, t in self.datasets.items()]

    def get_map(self, map_id):
        return {"id": map_id, "layers": list(self.maps[map_id]["layers"])}

    def create_map(self, name, description):
        self._maybe_fail("create_map", name)
        self._next += 1
        map_id = f"m-new-{self._next}"
        self.maps[map_id] = {"name": name, "visibility": "private", "layers": []}
        self.calls.append(("create_map", name))
        return map_id

    def add_layer(self, map_id, body):
        self._maybe_fail("add_layer", body["dataset_id"])
        self._next += 1
        self.maps[map_id]["layers"].append({"id": f"l-new-{self._next}", **body})
        self.calls.append(("add_layer", body["dataset_id"]))

    def delete_layer(self, map_id, layer_id):
        self._maybe_fail("delete_layer", layer_id)
        layers = self.maps[map_id]["layers"]
        self.maps[map_id]["layers"] = [x for x in layers if x["id"] != layer_id]
        self.calls.append(("delete_layer", layer_id))

    def delete_map(self, map_id):
        self._maybe_fail("delete_map", map_id)
        del self.maps[map_id]
        self.calls.append(("delete_map", map_id))

    def delete_dataset(self, ds_id, title):
        self._maybe_fail("delete_dataset", ds_id)
        if ds_id in self._refusals:
            raise self._refusals[ds_id]
        showing = [
            m
            for m, v in self.maps.items()
            if v["visibility"] != "private"
            and any(x["dataset_id"] == ds_id for x in v["layers"])
        ]
        if showing:
            raise _http_error(
                422,
                {
                    "detail": "Cannot delete: dataset is used in shared maps",
                    "code": "dataset_in_shared_maps",
                    "action": "delete",
                    "shared_maps": [
                        {"id": m, "name": self.maps[m]["name"]} for m in showing
                    ],
                },
            )
        for v in self.maps.values():
            v["layers"] = [x for x in v["layers"] if x["dataset_id"] != ds_id]
        del self.datasets[ds_id]
        self.calls.append(("delete_dataset", ds_id))


def _scene_layer(layer_id, ds_id):
    return {"id": layer_id, "dataset_id": ds_id, "layer_type": "raster_geolens"}


def _showcase(**extra_maps):
    return _ForceServer(
        {"d-1": "Sentinel-2 TCI one", "d-2": "Sentinel-2 TCI two"},
        {
            "m-1": {
                "name": SENTINEL,
                "visibility": "public",
                "layers": [_scene_layer("l-1", "d-1"), _scene_layer("l-2", "d-2")],
            },
            **extra_maps,
        },
    )


def _force(api, force_pinned):
    stale, pending, doomed = seeder._stale_sentinel_targets(api, SENTINEL)
    return seeder._clear_stale_sentinel(
        api, SENTINEL, doomed, stale, pending, True, force_pinned
    )


def test_a_kept_pinned_row_hands_its_scenes_to_a_private_map_before_they_go():
    api = _showcase()

    assert _force(api, force_pinned=False) == ["m-1"]

    assert api.calls == [
        ("create_map", PENDING),
        ("add_layer", "d-1"),
        ("add_layer", "d-2"),
        ("delete_layer", "l-1"),
        ("delete_layer", "l-2"),
        ("delete_dataset", "d-1"),
        ("delete_dataset", "d-2"),
        ("delete_map", "m-new-1"),
    ]
    assert api.datasets == {}
    assert list(api.maps) == ["m-1"]


def test_force_pinned_deletes_the_stale_row_once_its_scenes_are_held():
    api = _showcase()

    assert _force(api, force_pinned=True) == []

    assert api.calls[3:] == [
        ("delete_map", "m-1"),
        ("delete_dataset", "d-1"),
        ("delete_dataset", "d-2"),
        ("delete_map", "m-new-1"),
    ]
    assert api.datasets == {}
    assert api.maps == {}


_EVERY_STEP = [
    ("delete_dataset", "d-2", 0),  # the first try, before anything moved
    ("create_map", PENDING, 0),
    ("add_layer", "d-2", 0),
    ("delete_dataset", "d-2", 1),  # the retry, once the stale rows let go
    ("delete_map", "m-new-1", 0),
]


@pytest.mark.parametrize(
    ("force_pinned", "step"),
    [(False, step) for step in [*_EVERY_STEP, ("delete_layer", "l-2", 0)]]
    + [(True, step) for step in [*_EVERY_STEP, ("delete_map", "m-1", 0)]],
)
def test_a_rebuild_stopped_midway_is_finished_by_the_next_run(force_pinned, step):
    """Every scene stays on a map the next run reads, whichever step fails."""
    api = _showcase()
    api.fail_once(*step)

    with pytest.raises((httpx.HTTPStatusError, RuntimeError)):
        _force(api, force_pinned)
    _force(api, force_pinned)

    assert api.datasets == {}
    assert list(api.maps) == ([] if force_pinned else ["m-1"])


def test_a_dependent_vrt_still_aborts_with_the_stale_maps_standing():
    vrt = _http_error(
        409,
        {"detail": {"message": "used by a VRT", "dependent_vrts": [{"id": "v"}]}},
    )
    api = _showcase()
    api._refusals["d-1"] = vrt

    with pytest.raises(RuntimeError, match="dependent VRTs"):
        _force(api, force_pinned=True)

    assert api.calls == []


def test_a_scene_another_shared_map_holds_aborts_before_any_map_changes():
    api = _showcase(
        **{
            "m-other": {
                "name": "Someone's map",
                "visibility": "public",
                "layers": [_scene_layer("l-9", "d-1")],
            }
        }
    )

    with pytest.raises(RuntimeError, match="NOT deleted"):
        _force(api, force_pinned=True)

    assert api.calls == []
