# SPDX-License-Identifier: Apache-2.0
"""The run report of `geolens arcgis migrate`.

Hand-maintained. After a run, ``arcgis-migration-report.md`` and ``.json``
next to the state file cover every item of the plan, not only the ones this
run touched: counts by status, a row per item with its GeoLens ids and the
reason it ended as it did, what each unsupported type was saved as, and a
list of manual follow-ups. Both files are written at mode 0600 and pass
through the run's redactor, so a token that reached an error message is not
in them.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Container, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import arcgis_report as _report
from .arcgis_layer_properties import NOT_CARRIED, recorded_notes
from .arcgis_migrate_collections import DENIED
from .arcgis_migrate_cutover import (
    attachment_losses,
    current,
    groups_in_use,
    in_use,
    sharing_losses,
)
from .arcgis_migrate_export import dashboard_layout_follow_up, item_replacement
from .arcgis_migrate_groups import NO_GROUP, PUBLIC_BLOCKED, SHARING_LABELS
from . import arcgis_plan as _plan
from .arcgis_migrate_state import (
    DONE,
    EXISTS,
    FAILED,
    PENDING,
    SKIPPED,
    ItemState,
    MigrationState,
)
from .arcgis_portal import Redactor, redact_json

REPORT_JSON = "arcgis-migration-report.json"
REPORT_MD = "arcgis-migration-report.md"
_SETTLED = frozenset({DONE, EXISTS, SKIPPED})
_SKIPPED_LAYER = ("layer, not imported", "layer not imported")
_WAIT_REASON_CHARS = 200


def unmet_dependencies(
    item: Mapping[str, Any],
    items: Mapping[str, Mapping[str, Any]],
    state: MigrationState,
    after: Mapping[str, list[str]] | None = None,
) -> list[str]:
    """The plan items *item* still waits on: its ``depends_on`` and the items
    *after* says own service layers it shares, whose action makes datasets or
    a map and that haven't settled. An export_only or skip dependency makes
    nothing to wait for, and a removed one never runs. A StoryMap doesn't wait
    on a web map that failed, is unlisted or waits itself: its story links to
    that map instead, and a later run adds the scene."""
    story = item["type"] == "StoryMap"
    settled = _SETTLED | {FAILED} if story else _SETTLED
    return [
        dep
        for dep in [*item["depends_on"], *(after or {}).get(item["id"], [])]
        if dep in items
        and dep != item["id"]
        and not items[dep].get("removed")
        and items[dep]["action"] in _plan.IMPORTING
        and state.status(dep) not in settled
        and not (
            story
            and items[dep]["type"] != "StoryMap"
            and (
                items[dep].get("unlisted")
                or unmet_dependencies(items[dep], items, state, after)
            )
        )
    ]


def waits_on(
    unmet: Sequence[str],
    items: Mapping[str, Mapping[str, Any]],
    state: MigrationState,
) -> str:
    """``waits on`` each of *unmet* with its status and, when it failed, why."""
    shown = []
    for dep in unmet:
        status = state.status(dep)
        error = state.items[dep].error if dep in state.items else None
        if items.get(dep, {}).get("unlisted"):
            why = f"{status}, missing from the inventory"
        elif status == FAILED and error:
            cut = error[:_WAIT_REASON_CHARS]
            why = f"{status}: {cut}{'...' if len(error) > len(cut) else ''}"
        else:
            why = status
        shown.append(f"{dep} ({why})")
    return "waits on " + ", ".join(shown)


def _follow_ups(
    plan: Mapping[str, Any],
    state: MigrationState,
    runnable: Container[str],
    owner_changes: Sequence[Mapping[str, str]],
    owner_unresolved: Sequence[Mapping[str, str]] = (),
    owner_conflicts: Sequence[Mapping[str, str]] = (),
    after: Mapping[str, list[str]] | None = None,
) -> list[dict[str, str]]:
    """What the operator still has to do, one entry per item and reason."""
    items = {item["id"]: item for item in plan["items"]}
    out: list[dict[str, str]] = []

    def add(item_id: str, kind: str, text: str) -> None:
        out.append({"item": item_id, "kind": kind, "text": text})

    for item in plan["items"]:
        entry = state.items.get(item["id"])
        status = state.status(item["id"])
        notes = list(entry.notes) if entry else []
        if status == FAILED and entry is not None:
            # The storage cap answers at the upload and the dataset cap at
            # the commit, so the commit's refusal is known by its message.
            error = entry.error or ""
            over_quota = "refused the upload" in error or "quota exceeded" in error
            add(item["id"], "quota" if over_quota else "failed", error or "failed")
        if item.get("kept_import"):
            add(
                item["id"],
                "import_kept",
                "the plan exports it because the portal shows it was added by "
                "URL, but an earlier run's import of it is recorded, so it stays "
                "an import_file item: reruns finish that import and keep its "
                "datasets up to date",
            )
        for note in notes:
            if any(marker in note for marker in _SKIPPED_LAYER):
                add(item["id"], "skipped_layer", note)
            elif note.startswith("layer ") and NOT_CARRIED in note:
                add(item["id"], "layer_properties", note)
            elif note.startswith("skipped"):
                add(item["id"], "skipped", note)
            elif note == PUBLIC_BLOCKED:
                add(
                    item["id"],
                    "public_blocked_by_policy",
                    note + "; make it public in GeoLens once the policy allows it",
                )
            elif note == NO_GROUP:
                add(
                    item["id"],
                    "private_no_matching_group",
                    note + "; share it with a group in GeoLens",
                )
            elif note == DENIED:
                add(
                    item["id"],
                    "collections",
                    note + "; file its datasets into the target collections by hand",
                )
        for note in recorded_notes(entry) if entry else []:
            if note not in notes:
                add(item["id"], "layer_properties", note)
        record = (entry.story or {}) if entry is not None else {}
        story = record.get("id")
        # A digest is recorded once a draft save of the StoryMap landed.
        if (
            story
            and record.get("digest")
            and not record.get("changed_in_geolens")
            and not record.get("gone")
        ):
            add(
                item["id"],
                "story_draft",
                f"review GeoLens story {story} and publish it: it arrived as a "
                "private draft",
            )
        if entry is not None and entry.loss_report_path:
            add(
                item["id"],
                "story_losses" if story else "web_map_losses",
                (
                    "parts of the StoryMap were not carried over into its story; see "
                    if story
                    else "parts of the web map were not carried over; see "
                )
                + entry.loss_report_path,
            )
        made = entry is not None and (entry.dataset_ids or entry.shared or entry.map_id)
        if item.get("removed"):
            add(
                item["id"],
                "removed",
                "gone from the portal; what it migrated stays in GeoLens"
                if made
                else "gone from the portal before it was migrated",
            )
        elif item.get("unlisted") and status not in _SETTLED:
            add(
                item["id"],
                "unlisted",
                "missing from the inventory the plan was last merged from; merge a "
                "complete inventory to run it",
            )
        for reason in sharing_losses(plan, state, item):
            add(
                item["id"],
                "under_shared",
                f"{reason}; check who it should be shared with in GeoLens",
            )
        layer = item.get("superseded_by")
        # An operator who changed the source file's action decided what it becomes.
        if layer and item["action"] == (item.get("defaults") or item)["action"]:
            layer_entry = state.items.get(layer)
            ids = (
                ", ".join(layer_entry.dataset_ids) if layer_entry else ""
            ) or "not migrated"
            add(
                item["id"],
                "superseded",
                f"a data file saved as a hosted layer; GeoLens dataset: {ids}",
            )
        if entry is not None and entry.export:
            if status == FAILED:
                add(
                    item["id"],
                    "export_incomplete",
                    "the export failed before it finished; rerun to retry",
                )
            if entry.export["partial"]:
                add(
                    item["id"],
                    "export_partial",
                    "some files were left out (over the size cap, or JSON that can't be "
                    "redacted); see the export errors",
                )
            for error in entry.export["errors"]:
                add(item["id"], "export_error", error)
        layout = dashboard_layout_follow_up(item, plan)
        if layout and not item.get("removed") and item["action"] != _plan.SKIP:
            add(item["id"], "dashboard_layout", layout)
        if entry is None or item.get("removed"):
            continue
        for reason in entry.stale:
            add(item["id"], "not_up_to_date", reason)
        if entry.owner_pending:
            add(
                item["id"],
                "owner_pending",
                f"with --unmapped-owner until its owner can take it: "
                f"{entry.owner_pending}; a later run hands it over",
            )
        for source, _dataset, has in attachment_losses(item, entry):
            found = (
                f"{source} has attachments"
                if has == "has"
                else f"couldn't check whether {source} has attachments"
            )
            add(
                item["id"],
                "attachments",
                f"{found}, which GeoLens doesn't import yet",
            )
        for text in _relationship_losses(item, entry):
            add(item["id"], "relationships", text)
    for unresolved in owner_unresolved:
        add(unresolved["item"], "owner_unresolved", unresolved["reason"])
    needed = groups_in_use(plan, state)
    for group_id, group in sorted(state.groups.items()):
        group = current(group)
        is_current = in_use(group) and group_id in needed
        for pending in (group.get("pending") or []) if is_current else []:
            add(
                f"group {group_id}",
                "member_pending",
                f"{pending['member']} isn't in GeoLens group {group['name']} yet: "
                f"{pending['reason']}; a later run adds them",
            )
    for change in owner_changes:
        add(
            change["item"],
            "owner_changed",
            f"migrated before its owner changed to {change['owner']}; "
            "it was not imported again, so "
            + (
                "rerun with it selected to hand it over, or transfer it by hand"
                if change.get("unattempted")
                else "transfer it by hand"
            ),
        )
    for conflict in owner_conflicts:
        add(
            conflict["item"],
            "owner_conflict",
            f"its ArcGIS owner is now {conflict['portal_owner']}, but the plan's "
            f"target.owner keeps it with {conflict['owner']}",
        )
    for item in plan["items"]:
        if (
            state.status(item["id"]) != PENDING
            or item["action"] == _plan.SKIP
            or item.get("removed")
            or item.get("unlisted")
        ):
            continue
        if item["action"] not in runnable:
            add(
                item["id"],
                "not_available",
                f"the {item['action']} action can't run yet",
            )
        unmet = unmet_dependencies(item, items, state, after)
        if unmet:
            add(item["id"], "unresolved_dependency", waits_on(unmet, items, state))
    for item in plan["items"]:
        if (
            item["action"] == _plan.SKIP
            or state.status(item["id"]) == SKIPPED
            or item.get("removed")
            or item.get("unlisted")
        ):
            continue
        for dep in item["depends_on"]:
            if dep not in items:
                add(
                    item["id"],
                    "unresolved_dependency",
                    f"depends on {dep}, not in the plan",
                )
            elif items[dep].get("removed") and state.status(dep) not in _SETTLED:
                add(
                    item["id"],
                    "unresolved_dependency",
                    f"depends on {dep}, gone from the portal before it was migrated",
                )
    return out


def _relationship_losses(item: Mapping[str, Any], entry: ItemState) -> list[str]:
    """One line per relationship class of a migrated service item, which
    GeoLens doesn't carry over. Both layers of a class declare it; it is listed
    once. A class with no name is told apart by its id."""
    if item["action"] != _plan.IMPORT_LAYERS:
        return []
    lines: dict[tuple[str | int | None, frozenset[str]], str] = {}
    for layer, records in (entry.relationships or {}).items():
        for rel in records:
            related = rel["related"]
            # Without a stated role the direction isn't known, so none is claimed.
            if rel["role"] == "Origin":
                ends = f"from layer {layer} (origin) to layer {related} (destination)"
            elif rel["role"] == "Destination":
                ends = f"from layer {related} (origin) to layer {layer} (destination)"
            else:
                ends = f"between layers {' and '.join(sorted((layer, related)))}"
            detail = f"{rel['cardinality']}, " if rel["cardinality"] else ""
            lines.setdefault(
                (rel["name"] or rel["id"], frozenset((layer, related))),
                f"relationship class {rel['name'] or '(unnamed)'} {ends}, "
                f"{detail}which GeoLens doesn't import",
            )
    return list(lines.values())


def _export_section(
    plan: Mapping[str, Any], state: MigrationState
) -> list[dict[str, Any]]:
    rows = []
    for item in plan["items"]:
        entry = state.items.get(item["id"])
        if entry is not None and entry.export:
            rows.append(
                {
                    "item": item["id"],
                    "type": item["type"],
                    "title": item["title"],
                    "path": entry.export["path"],
                    "bytes": entry.export["bytes"],
                    "partial": entry.export["partial"],
                    # A failed export holds what was fetched, not all of it.
                    "incomplete": entry.status == FAILED,
                    "errors": entry.export["errors"],
                    "replacement": item_replacement(item, plan, state),
                    "superseded_by": item.get("superseded_by"),
                }
            )
    return rows


def _cutover_section(
    state: MigrationState, cutover: Mapping[str, Any] | None
) -> dict[str, Any] | None:
    """This run's cutover checks, or when an earlier run was marked final.
    A refused run keeps the earlier marking as ``earlier``."""
    if cutover is not None:
        section = {
            **cutover,
            "at": (state.cutover or {}).get("at") if cutover["marked"] else None,
        }
        if state.cutover and not cutover["marked"]:
            section["earlier"] = {
                "at": state.cutover["at"],
                "accepted": state.cutover["accepted"],
            }
        return section
    if state.cutover:
        return {
            "marked": True,
            "refused": [],
            "accepted": state.cutover["accepted"],
            "checks": [],
            "at": state.cutover["at"],
        }
    return None


def build_run_report(
    plan: Mapping[str, Any],
    state: MigrationState,
    *,
    runnable: Container[str] = (),
    owner_changes: Sequence[Mapping[str, str]] = (),
    owner_unresolved: Sequence[Mapping[str, str]] = (),
    owner_conflicts: Sequence[Mapping[str, str]] = (),
    stopped: str | None = None,
    cutover: Mapping[str, Any] | None = None,
    generated_at: str | None = None,
    members_removed: Mapping[str, Sequence[str]] | None = None,
    sharing_changes: Sequence[Mapping[str, Any]] | None = None,
    after: Mapping[str, list[str]] | None = None,
) -> dict[str, Any]:
    """The report of the whole plan as of *state*; *members_removed* holds the
    users this run removed from each ArcGIS group's GeoLens group,
    *sharing_changes* the GeoLens groups it shared items with or took off, and
    *after* the items owning service layers an item shares, which it waits on."""
    rows = []
    for item in plan["items"]:
        entry = state.items.get(item["id"])
        rows.append(
            {
                "id": item["id"],
                "title": item["title"],
                "type": item["type"],
                "action": item["action"],
                "status": state.status(item["id"]),
                "dataset_ids": list(entry.dataset_ids) if entry else [],
                "map_id": entry.map_id if entry else None,
                "owner_id": entry.owner_id if entry else None,
                "reason": (entry.error or None) if entry else None,
                "notes": list(entry.notes) if entry else [],
                "loss_report": entry.loss_report_path if entry else None,
            }
        )
    counts = Counter(row["status"] for row in rows)
    return {
        "generated_at": generated_at
        or datetime.now(tz=UTC).isoformat().replace("+00:00", "Z"),
        "portal": plan["portal"]["url"],
        "counts": dict(sorted(counts.items())),
        "stopped": stopped,
        "cutover": _cutover_section(state, cutover),
        "items": rows,
        "unsupported": _export_section(plan, state),
        "groups": [
            {
                "arcgis_group": group_id,
                "name": group.get("name") if in_use(group) else None,
                "id": group.get("id"),
                "created": bool(group.get("created")),
                "members": dict(sorted((group.get("members") or {}).items())),
                "members_added": len(group.get("added") or []),
                "members_pending": len(group.get("pending") or []),
                "members_unsynced": len(group.get("unsynced") or []),
                "members_unread": group.get("members_unread"),
                "members_removed": list((members_removed or {}).get(group_id, [])),
            }
            for group_id, group in sorted(
                (g, current(r)) for g, r in state.groups.items()
            )
        ],
        "sharing_changes": [dict(row) for row in sharing_changes or []],
        "follow_ups": _follow_ups(
            plan,
            state,
            runnable,
            owner_changes,
            owner_unresolved,
            owner_conflicts,
            after,
        ),
        "loss_reports": sorted(
            {row["loss_report"] for row in rows if row["loss_report"]}
        ),
    }


def _cutover_lines(cutover: Mapping[str, Any] | None) -> list[str]:
    if cutover is None:
        return []
    esc = _report.md_escape
    marked = cutover if cutover["marked"] else cutover.get("earlier")
    lines = []
    if marked:
        accepted = ", ".join(marked["accepted"]) or "none"
        lines += [
            f"**Cut over** at {esc(marked['at'])}; losses accepted: {esc(accepted)}",
            "",
        ]
    if not cutover["marked"]:
        lines += [
            "**Cutover refused:** " + esc(", ".join(cutover["refused"])),
            "",
        ]
    for check in cutover["checks"]:
        lines.append(f"- `{check['check']}`")
        lines += [
            f"  - {esc(found['item'])}: {esc(found['reason'])}"
            for found in check["items"]
        ]
    return lines + ([""] if cutover["checks"] else [])


def render_run_markdown(report: Mapping[str, Any]) -> str:
    esc = _report.md_escape
    lines = [
        "# ArcGIS migration report",
        "",
        f"Portal: {esc(report['portal'])}  ",
        f"Generated: {esc(report['generated_at'])}",
        "",
    ]
    if report["stopped"]:
        lines += [f"**The run stopped:** {esc(report['stopped'])}", ""]
    lines += _cutover_lines(report.get("cutover"))
    lines += ["## Counts", ""]
    lines += _report.md_table(
        ["Status", "Items"], ([esc(s), str(n)] for s, n in report["counts"].items())
    )
    lines += ["", "## Manual follow-ups", ""]
    if report["follow_ups"]:
        for follow in report["follow_ups"]:
            lines.append(
                f"- `{follow['kind']}` {esc(follow['item'])}: {esc(follow['text'])}"
            )
    else:
        lines.append("None.")
    lines += ["", "## Items", ""]
    lines += _report.md_table(
        ["Item", "Title", "Type", "Action", "Status", "GeoLens", "Reason"],
        (
            [
                esc(r["id"]),
                esc(r["title"]),
                esc(r["type"]),
                esc(r["action"]),
                esc(r["status"]),
                esc(", ".join(r["dataset_ids"]) or r["map_id"] or ""),
                esc(r["reason"] or "; ".join(r["notes"])),
            ]
            for r in report["items"]
        ),
    )
    if report.get("groups"):
        lines += ["", "## GeoLens groups for ArcGIS groups", ""]
        lines += _report.md_table(
            [
                "ArcGIS group",
                "GeoLens group",
                "Made by this command",
                "Members added",
                "Pending",
                "Not in it",
                "Unread",
            ],
            (
                [
                    esc(g["arcgis_group"]),
                    esc(g["name"] or ""),
                    "yes" if g["created"] else "no",
                    str(g["members_added"]),
                    str(g["members_pending"]),
                    str(g["members_unsynced"]),
                    esc(g["members_unread"] or ""),
                ]
                for g in report["groups"]
            ),
        )
        for g in report["groups"]:
            if g["members"]:
                lines += [
                    "",
                    f"ArcGIS members of {esc(g['arcgis_group'])} found in GeoLens:",
                    "",
                ]
                lines += [
                    f"- {esc(member)}: {esc(user)}"
                    for member, user in g["members"].items()
                ]
            if g["members_removed"]:
                lines += [
                    "",
                    f"Removed from {esc(g['name'] or g['arcgis_group'])} after "
                    "leaving the ArcGIS group: "
                    + ", ".join(esc(user) for user in g["members_removed"]),
                ]
    if report.get("sharing_changes"):
        lines += ["", "## Item sharing changed by this run", ""]
        for row in report["sharing_changes"]:
            for key, text in SHARING_LABELS.items():
                if row[key]:
                    lines.append(
                        f"- {esc(row['item'])}: {text} "
                        + ", ".join(esc(g) for g in row[key])
                    )
    for heading, superseded in (
        ("Items GeoLens can't host", False),
        ("Source files published as hosted layers", True),
    ):
        section = [
            r for r in report["unsupported"] if bool(r["superseded_by"]) is superseded
        ]
        if not section:
            continue
        lines += ["", f"## {heading}", ""]
        by_type: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
        for row in section:
            by_type.setdefault((row["type"], row["replacement"]), []).append(row)
        for (item_type, replacement), rows in sorted(by_type.items()):
            lines += [f"### {esc(item_type)}", "", esc(replacement), ""]
            for row in rows:
                flag = " (partial)" if row["partial"] else ""
                if row["incomplete"]:
                    flag += " (incomplete: the export failed, rerun to retry)"
                lines.append(f"- {esc(row['title'])}: `{row['path']}`{flag}")
            lines.append("")
    if report["loss_reports"]:
        lines += ["## Loss reports", ""]
        lines += [f"- `{path}`" for path in report["loss_reports"]]
        lines.append("")
    return "\n".join(lines).rstrip("\n") + "\n"


def write_run_report(
    directory: Path, report: Mapping[str, Any], redact: Redactor
) -> tuple[Path, Path]:
    """Write both report files into *directory* and return their paths."""
    directory.mkdir(parents=True, exist_ok=True)
    safe = redact_json(report, redact)
    json_path, md_path = directory / REPORT_JSON, directory / REPORT_MD
    _report.write_private(json_path, json.dumps(safe, indent=2, sort_keys=True) + "\n")
    _report.write_private(md_path, redact(render_run_markdown(safe)))
    return json_path, md_path
