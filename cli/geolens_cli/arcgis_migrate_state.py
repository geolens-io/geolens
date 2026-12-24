# SPDX-License-Identifier: Apache-2.0
"""The state file `geolens arcgis migrate` resumes from.

Hand-maintained. One JSON file (mode 0600) records, per plan item, what the
migration did: its status, the GeoLens ids it created or found, the owner it
handed them to, and the last error. Errors pass through the run's redactor
before they are stored, so the file never holds a token or password.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from . import arcgis_report as _report
from .arcgis_portal import Redactor, holds_secret, redact_json

STATE_FILENAME = "arcgis-migration-state.json"
# v2 adds what a rerun compares and waits on, v3 the GeoLens groups made for
# ArcGIS groups, and v4 what this command's own writes added, which a rerun may
# take away again: a made group's members (``joined``) and each object's
# groups (``granted``), and v5 the ArcGIS owner each item's owner follows and
# a handover left incomplete, v6 a web map's unconfirmed save and the layers
# its translation still owes, and v7 the service layers an item borrows from
# the item owning them (``shared``), and v8 the GeoLens story a StoryMap
# became (``story``). An older CLI refuses the file rather than rewriting it
# without them. A v3 file records neither, so a rerun removes nothing it added
# before.
STATE_VERSION = "8"
_READABLE_VERSIONS = ("1", "2", "3", "4", "5", "6", "7", STATE_VERSION)

PENDING = "pending"
RUNNING = "running"
DONE = "done"
EXISTS = "exists"
FAILED = "failed"
SKIPPED = "skipped"
STATUSES = (PENDING, RUNNING, DONE, EXISTS, FAILED, SKIPPED)
FINISHED = frozenset({DONE, EXISTS})
MAX_ERROR_CHARS = 2000


_HELD_LOCKS: list[Any] = []


def _lock_exclusive(handle: Any) -> None:
    """Take a non-blocking exclusive lock on an open file; ``OSError`` if
    another process holds it."""
    try:
        import fcntl
    except ImportError:
        import msvcrt  # Windows

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        return
    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)


def release_locks() -> None:
    """Release every state file lock this process took."""
    while _HELD_LOCKS:
        _HELD_LOCKS.pop().close()


class StateError(Exception):
    """The state file can't be read, or belongs to another portal."""


def whole_number(value: Any) -> int | None:
    """*value* when it is an int, and not a bool, else None."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def aware_time(value: Any) -> datetime | None:
    """*value* as a timezone-aware datetime when it is an ISO time with an
    offset, else None."""
    try:
        when = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None
    return when if when is not None and when.tzinfo is not None else None


def _uuid(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        UUID(value)
    except ValueError:
        return False
    return True


def _joined(record: Mapping[str, Any]) -> bool:
    """Whether a group record's ``joined`` maps user ids it also lists as
    added to the ArcGIS names they were added for."""
    joined = record.get("joined", {})
    return (
        isinstance(joined, dict)
        and all(
            _uuid(user_id)
            and isinstance(names, list)
            and all(isinstance(n, str) for n in names)
            for user_id, names in joined.items()
        )
        and set(joined) <= set(record.get("added") or [])
    )


def _group_record(record: Any) -> bool:
    """Whether *record* has the shape of a state file group record."""
    return (
        isinstance(record, dict)
        and isinstance(record.get("id"), str | None)
        and isinstance(record.get("name"), str | None)
        and isinstance(record.get("created", False), bool)
        and all(
            isinstance(record.get(key, []), list)
            for key in ("added", "pending", "unsynced")
        )
        and all(
            isinstance(p, dict) and isinstance(p.get("member"), str)
            for key in ("pending", "unsynced")
            for p in record.get(key, [])
        )
        and _joined(record)
    )


def _now() -> str:
    return datetime.now(tz=UTC).isoformat().replace("+00:00", "Z")


@dataclass
class ItemState:
    status: str = PENDING
    dataset_ids: list[str] = field(default_factory=list)
    record_ids: list[str] = field(default_factory=list)
    map_id: str | None = None
    # ArcGIS operational layer id -> the map layer made for it, which a story
    # map's conversion and a later re-translation locate layers by.
    layer_ids: dict[str, str] = field(default_factory=dict)
    job_ids: list[str] = field(default_factory=list)
    # Service layer (its id, or its name) -> the dataset imported from it, so
    # a rerun never imports a layer twice, even after its dataset changed owner.
    layer_datasets: dict[str, str] = field(default_factory=dict)
    # Service layer -> the notes on what its import left out, kept with the
    # pin so a retry whose optional layer read fails still reports them.
    layer_notes: dict[str, list[str]] = field(default_factory=dict)
    # Service layer -> the note saying its properties weren't read, for a layer
    # that has none of its own recorded.
    layers_unread: dict[str, list[str]] = field(default_factory=dict)
    # Datasets GeoLens already held that the import reused, whose owner's
    # edits from before the migration are taken as they are.
    reused: list[str] = field(default_factory=list)
    # Service layer -> the dataset another plan item over the same service
    # imported and writes; this item never writes it.
    shared: dict[str, str] = field(default_factory=dict)
    # Layer -> its committed ingest job, until the job yields the dataset.
    layer_jobs: dict[str, str] = field(default_factory=dict)
    # The coordinate columns a CSV's pending upload job is committed with.
    file_columns: dict[str, str] = field(default_factory=dict)
    # A multi-layer file's fan-out, recorded before it is sent: the parent
    # upload job and the layers asked for.
    fan_out: dict[str, Any] | None = None
    # A file's upload job from the upload until its preview has chosen how it
    # is committed, so a rerun after a failed preview does not upload again.
    pending_upload: str | None = None
    # The service the pins above belong to; None in a file written before it
    # was recorded, which a rerun adopts rather than distrusts.
    service_url: str | None = None
    collection_ids: list[str] = field(default_factory=list)
    # The export bundle of an export_only item: folder, bytes, partial, errors.
    export: dict[str, Any] | None = None
    owner_id: str | None = None
    notes: list[str] = field(default_factory=list)
    error: str | None = None
    loss_report_path: str | None = None
    # A web map's loss payload from the import until its report file is written.
    pending_loss: dict[str, Any] | None = None
    # The portal item's modified time when a web map was read for its import,
    # which a rerun compares to report a map changed since.
    portal_modified: int | None = None
    # Hash of the summary a file written before the baseline wrote; read only
    # when a dataset has no baseline.
    metadata_hash: str | None = None
    # Dataset -> the item metadata this command last wrote there (title,
    # summary, attribution, license, source_organization, keywords), so a rerun
    # can tell a field it wrote from one someone edited in GeoLens.
    metadata_baseline: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Dataset -> {"title": the title, NFC, its import or this command's last
    # write of the plan's title gave it, or the one a dataset GeoLens already
    # held had when it was adopted}; {} when that isn't known, so a rerun
    # keeps a title that differs from the plan's. Recorded as each is confirmed.
    title_baseline: dict[str, dict[str, str]] = field(default_factory=dict)
    # Dataset -> its GeoLens updated_at, feature count and data revision when
    # this command last left it, so a rerun can tell a change made since.
    last_update: dict[str, dict[str, Any]] = field(default_factory=dict)
    # The migrated map's owner and updated_at as this command last left it,
    # so a deferred handover leaves a map somebody changed since.
    map_snapshot: dict[str, str] | None = None
    # Dataset -> the refresh run ({"run": id}), replacement upload job
    # ({"job": id}), refresh request not yet answered ({"pending": run total})
    # or run held for review ({"blocked": id}), with the data revision it was
    # sent with, until its outcome is settled.
    refreshing: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Imported service layer or data file -> whether the probe or the preview
    # reported attachments (None: it didn't say); None until a version that
    # records it reads the source.
    attachments: dict[str, bool | None] | None = None
    # Imported service layer -> the relationship classes it declares, as
    # {"id", "name", "related", "cardinality", "role"}; None until probed by this
    # version.
    relationships: dict[str, list[dict[str, Any]]] | None = None
    # Why the item sits with --unmapped-owner instead of its plan owner.
    owner_pending: str | None = None
    # The ArcGIS owner the item's GeoLens owner was last decided from, so a
    # rerun can tell a portal owner change from an owner_map edit.
    portal_owner: str | None = None
    # A handover started and didn't finish, so the item's objects may have
    # different owners until a later handover moves the rest.
    handover_incomplete: bool = False
    # What of the item GeoLens doesn't import, such as a service's raster
    # layers; cutover counts each as a loss.
    left_behind: list[str] = field(default_factory=list)
    # Set when the item's import stage finished: the service's left-out layer
    # notes and, per imported layer, its label and layer id, from which a rerun
    # gives the recorded datasets the plan's current title and visibility
    # without probing the service again.
    import_pass: dict[str, Any] | None = None
    # Layer key -> label, layer id and reason of each layer GeoLens refused
    # for good in the last import pass, which titles, web maps and cutover
    # still account for.
    refused_layers: dict[str, dict[str, Any]] = field(default_factory=dict)
    # The layer keys the last import pass set out to import, which tells a
    # service whose every layer was refused from one with a layer still owed.
    pass_layers: list[str] = field(default_factory=list)
    # Dataset -> the visibility this command last gave it, at its import
    # commit or a later write of the plan's, so a rerun can tell a portal
    # sharing change from an edit made in GeoLens. Recorded as each lands;
    # without one a rerun keeps a visibility that differs from the plan's.
    visibility: dict[str, str] = field(default_factory=dict)
    # Dataset or map id -> the GeoLens groups this command shared it with,
    # which a rerun doesn't add again after someone removed one in GeoLens.
    groups: dict[str, list[str]] = field(default_factory=dict)
    # Dataset or map id -> the groups among those that this command's own
    # writes added, the only ones a rerun removes when the plan drops them.
    granted: dict[str, list[str]] = field(default_factory=dict)
    # Dataset or map id -> groups left on it that the plan no longer names and
    # that no write of this command is known to have added, already reported.
    kept: dict[str, list[str]] = field(default_factory=dict)
    # Operational layers the last translation of a web map left out because
    # their datasets couldn't be read, which a later run translates again.
    skipped_layers: list[str] = field(default_factory=list)
    # Map layer id -> the dataset it shows, which tells a row hidden from the
    # run from one a save deleted.
    row_datasets: dict[str, str] = field(default_factory=dict)
    # Map layer id -> the paint, layout, style_config and layer_type the server
    # held at the last confirmed save, which a lost save is checked against.
    layer_styles: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Operational layers the last translation left unapplied: a dropped layer
    # whose map layer stayed hidden from the run, and one whose service isn't
    # imported yet. A rerun translates the map again until none is left.
    pending_layers: list[str] = field(default_factory=list)
    # A web map save sent and not yet confirmed: the map, a fingerprint of the
    # body, and the bookkeeping the save implies. A rerun that finds the map
    # changed adopts it only when the map still matches the fingerprint.
    pending_write: dict[str, Any] | None = None
    # Why the last rerun couldn't bring the item up to date.
    stale: list[str] = field(default_factory=list)
    # The GeoLens story a StoryMap became: its id, the draft revision and
    # updated_at this command last left it at, a digest of what it wrote, its
    # uploaded images by sha256, the marker summary of a create not yet
    # settled, and a draft save not yet answered (arcgis_migrate_stories).
    story: dict[str, Any] | None = None
    started_at: str | None = None
    finished_at: str | None = None

    def exported_not_imported(self) -> bool:
        """Whether the item finished as an export and holds nothing imported,
        so a plan that now imports it has work left."""
        return bool(
            self.status in FINISHED
            and self.export is not None
            and not (
                self.dataset_ids or self.layer_datasets or self.shared or self.map_id
            )
        )

    def refusals(self, url: str | None) -> dict[str, dict[str, Any]]:
        """The layers this item's import refused for good, when they were
        refused on the service at *url*, the one the item names now; a
        refusal of a service it no longer names counts for nothing."""
        if not url or self.service_url != url:
            return {}
        return self.refused_layers

    def unsettled_reason(self) -> str | None:
        """Why a web map isn't up to date while a save's outcome is unknown."""
        if self.pending_write is None:
            return None
        return "the web map's last save has no recorded outcome; a rerun settles it"

    def owed_reason(self) -> str | None:
        """Why a web map isn't up to date while *pending_layers* is set."""
        if not self.pending_layers:
            return None
        shown = ", ".join(self.pending_layers[:5])
        more = len(self.pending_layers) - 5
        return (
            f"{len(self.pending_layers)} web map layer(s) are not in the GeoLens "
            f"map yet: {shown}{f' and {more} more' if more > 0 else ''}; "
            "a rerun tries again"
        )

    @classmethod
    def from_dict(cls, data: Any) -> ItemState:
        if not isinstance(data, dict) or data.get("status") not in STATUSES:
            raise ValueError("item entry without a known status")
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})


class _Masker:
    """Masks, in place, every string, key or value, that holds a secret
    registered with *redact*. A key that would mask to a name its container
    already has is left as it is and recorded in *collided* by item and
    member; strings found clean go in *clean* and aren't read again."""

    def __init__(self, redact: Any, clean: set[str]) -> None:
        self.redact = redact
        self.clean = clean
        self.collided: list[str] = []

    def text(self, value: str) -> str:
        if value in self.clean:
            return value
        if holds_secret(value, self.redact):
            return self.redact(value)
        self.clean.add(value)
        return value

    def forget_baselines(self, baselines: Any) -> None:
        """Drop each baseline value and keyword that holds a secret: a
        baseline authorizes a write when GeoLens still holds it, so a masked
        one could match text it never wrote. Dropped, the field counts as
        having no recorded value."""
        for baseline in baselines.values() if isinstance(baselines, dict) else ():
            if not isinstance(baseline, dict):
                continue
            for name, written in list(baseline.items()):
                if isinstance(written, str) and self.text(written) != written:
                    del baseline[name]
                elif name == "keywords" and isinstance(written, list):
                    written[:] = [
                        w
                        for w in written
                        if not isinstance(w, str) or self.text(w) == w
                    ]

    def __call__(self, value: Any, path: tuple[str, ...]) -> Any:
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, ItemState):
            self.forget_baselines(value.metadata_baseline)
            self.forget_baselines(value.title_baseline)
            for f in fields(ItemState):
                inner = (*path, f.name)
                setattr(value, f.name, self(getattr(value, f.name), inner))
        elif isinstance(value, list):
            for i, item in enumerate(value):
                value[i] = self(item, path)
        elif isinstance(value, dict):
            for key in list(value):
                name = self.text(key) if isinstance(key, str) else key
                value[key] = self(value[key], (*path, str(name)))
                if name == key:
                    continue
                if name in value:
                    self.collided.append(_place(path))
                else:
                    value[name] = value.pop(key)
        return value


def _place(path: tuple[str, ...]) -> str:
    """The item and member *path* falls in, or the top-level member; the path
    holds masked names only."""
    if len(path) >= 3 and path[0] == "items":
        return f"item {path[1]}, member {path[2]}"
    return f"the state's {path[0]}" if path else "the state"


def _written(value: Any, redact: Any) -> Any:
    """*value* without the entries whose key still holds a secret, those
    ``_Masker`` left because masking would merge them with another."""
    if isinstance(value, dict):
        return {
            k: _written(v, redact)
            for k, v in value.items()
            if not (isinstance(k, str) and holds_secret(k, redact))
        }
    if isinstance(value, list):
        return [_written(v, redact) for v in value]
    return value


class MigrationState:
    """Per-item progress for one plan, saved after every change."""

    def __init__(
        self,
        path: Path,
        portal_url: str,
        instance: str,
        redact: Redactor,
        *,
        persist: bool = True,
    ) -> None:
        self.path = path
        # Strings found to hold no secret, as of the redactor version that
        # checked them, and why entries were left out of the file.
        self._clean: set[str] = set()
        self._clean_version = getattr(redact, "version", None)
        self.left_out: list[str] = []
        self.portal_url = portal_url
        self.instance = instance
        self.items: dict[str, ItemState] = {}
        # Collection name the plan asked for -> the collection this run made
        # for it, which may carry the portal's name as a prefix.
        self.collections: dict[str, str] = {}
        # When `migrate --cutover` passed its checks, and the losses accepted.
        self.cutover: dict[str, Any] | None = None
        # ArcGIS group id -> the GeoLens group this command created for it:
        # its id and name, the members it added or found there (``added``),
        # those it added itself with the ArcGIS names they were added for
        # (``joined``), and those still pending.
        self.groups: dict[str, dict[str, Any]] = {}
        self._redact = redact
        self._persist = persist

    @classmethod
    def load(
        cls,
        path: Path,
        portal_url: str,
        instance: str,
        redact: Redactor,
        *,
        persist: bool = True,
    ) -> MigrationState:
        """The state at *path*, or an empty one when the file doesn't exist.

        Refuses a file written for another portal or another GeoLens
        instance: its item ids would be matched against the wrong
        organization, or its GeoLens ids against the wrong catalog. With
        *persist*, holds an exclusive lock on ``<path>.lock`` until
        ``release_locks``, so two runs can't import the same items at once.
        """
        state = cls(path, portal_url, instance, redact, persist=persist)
        if persist:
            state._lock()
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return state
        except OSError as exc:
            raise StateError(
                f"can't read the state file {path}: {exc.strerror}"
            ) from None
        except UnicodeDecodeError:
            raise StateError(
                f"the state file {path} is not a migration state v{STATE_VERSION} "
                "file (not UTF-8 text)"
            ) from None
        try:
            data = json.loads(raw)
            version = data.get("schema_version")
            if version not in _READABLE_VERSIONS:
                if (
                    isinstance(version, str)
                    and version.isdecimal()
                    and int(version) > int(STATE_VERSION)
                ):
                    raise StateError(
                        f"the state file {path} was written by a newer geolens-cli "
                        f"(state version {version}); upgrade geolens-cli to use it"
                    )
                raise ValueError("unknown schema_version")
            items = {
                str(item_id): ItemState.from_dict(entry)
                for item_id, entry in data["items"].items()
            }
            collections = {
                str(k): str(v) for k, v in data.get("collections", {}).items()
            }
            cutover = data.get("cutover")
            if cutover is not None and not isinstance(cutover, dict):
                raise ValueError("cutover is not an object")
            groups = data.get("groups", {})
            if not isinstance(groups, dict) or not all(
                _group_record(g) for g in groups.values()
            ):
                raise ValueError("groups holds a malformed group record")
            recorded_portal = data["portal_url"]
            recorded_instance = data["geolens_instance"]
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise StateError(
                f"the state file {path} is not a migration state v{STATE_VERSION} "
                f"file ({exc})"
            ) from None
        if recorded_portal != portal_url:
            raise StateError(
                f"the state file {path} records a migration from {recorded_portal}, "
                f"not {portal_url}; pass --state with another path"
            )
        if recorded_instance != instance:
            raise StateError(
                f"the state file {path} records a migration into {recorded_instance}, "
                f"not {instance}; pass --state with another path"
            )
        state.items = items
        state.collections = collections
        state.cutover = cutover
        state.groups = groups
        # An earlier version could write the run's credential into the file.
        state.mask()
        return state

    def _lock(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(f"{self.path}.lock", "a+")
        try:
            _lock_exclusive(handle)
        except OSError:
            handle.close()
            raise StateError(
                f"another `geolens arcgis migrate` run is using {self.path}; "
                "wait for it to finish"
            ) from None
        _HELD_LOCKS.append(handle)

    def status(self, item_id: str) -> str:
        entry = self.items.get(item_id)
        return entry.status if entry else PENDING

    def item(self, item_id: str) -> ItemState:
        return self.items.setdefault(item_id, ItemState())

    def start(self, item_id: str) -> ItemState:
        entry = self.item(item_id)
        entry.status = RUNNING
        entry.error = None
        entry.started_at = _now()
        entry.finished_at = None
        return entry

    def finish(
        self, item_id: str, status: str, error: str | None = None, *, save: bool = True
    ) -> None:
        entry = self.item(item_id)
        entry.status = status
        entry.error = self.clean(error) if error else None
        entry.finished_at = _now()
        if save:
            self.save()

    def clean(self, text: str) -> str:
        """*text* redacted and shortened, safe to store in the file."""
        return redact_json(text, self._redact)[:MAX_ERROR_CHARS]

    def mask(self) -> None:
        """Mask, in memory, every string that holds a secret registered by
        now, so the file and later comparisons see the same value. Entries
        masking would merge stay as they are, are left out of the file and
        listed in ``left_out``."""
        version = getattr(self._redact, "version", None)
        if self._clean_version != version:
            self._clean = set()
            self._clean_version = version
        masker = _Masker(self._redact, self._clean)
        for name in ("collections", "cutover", "groups", "items"):
            setattr(self, name, masker(getattr(self, name), (name,)))
        for place in masker.collided:
            note = (
                f"{place} has two entries whose names differ only by this run's "
                "ArcGIS credential; one was left out of the state file"
            )
            if note not in self.left_out:
                self.left_out.append(note)

    def save(self) -> None:
        if not self._persist:
            return
        self.mask()
        payload = {
            "schema_version": STATE_VERSION,
            "portal_url": self.portal_url,
            "geolens_instance": self.instance,
            "collections": self.collections,
            "cutover": self.cutover,
            "groups": self.groups,
            "items": {k: vars(v) for k, v in self.items.items()},
        }
        if self.left_out:
            payload = _written(payload, self._redact)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Rewritten after every item, so compact: a plan can hold 10,000 items.
        _report.write_private(self.path, json.dumps(payload, separators=(",", ":")))
