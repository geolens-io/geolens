# SPDX-License-Identifier: Apache-2.0
"""The ``import_layers`` action of `geolens arcgis migrate`.

Hand-maintained. Imports every feature layer and table of one ArcGIS service
item through GeoLens's own service import: probe the item's URL, then preview
and commit each layer, then wait for its ingest job. GeoLens fetches the
service server-side under its SSRF checks; this module never contacts it.
A non-public item's requests carry the run's ArcGIS token as ``auth`` on the
probe, the preview and the commit, since each reads the credential from its
own body. A rerun of an item whose import stage finished takes none of those
requests: it resumes from the state file's recorded pass.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from typing import Any
from urllib.parse import unquote, urlsplit
from uuid import UUID

from ._sdk_helpers import PollDeadlineExceeded, long_request_timeout, poll_until
from .arcgis_inventory import external_by_url
from .arcgis_layer_properties import (
    property_notes,
    unread,
    unread_note,
    unread_note_for,
    label_for,
)
from .arcgis_migrate_session import (
    kept_visibility_note,
    wrote_last,
    GeoLensError,
    ItemFailed,
    ItemResult,
    MigrationContext,
    StopRun,
    changed_before_handover,
    operator_or_nobody_wrote_last,
    refuse_credentials,
    writable,
)
from .arcgis_migrate_shared import gone_note, migrated, reuse_note, wider_note
from .arcgis_migrate_state import DONE, EXISTS, MAX_ERROR_CHARS, SKIPPED, ItemState

GROUP_LAYER = "Group Layer"
MAX_TITLE = 500
JOB_POLL_INTERVAL = 5.0
JOB_TIMEOUT = 3600.0
_JOB_FAILED = frozenset({"failed", "cancelled", "fanned_out"})
# GeoLens answers a service's token refusal with a 403 carrying this text, and
# a missing credential store with this code.
_TOKEN_REFUSED = "Provide a valid ArcGIS token"
_STORE_UNAVAILABLE = "credential_store_unavailable"
# GeoLens's answer to a commit of a job that was committed before.
_ALREADY_COMMITTED = "already processed"
# The note an import with no importable layer ends with, fresh or resumed.
_NO_LAYER_NOTE = "the service has no layer to import"
# Preview refusal codes that come from the layer's own definition, which a
# rerun can't change: the layer holds no rows, or multipatch geometry.
PERMANENT_REFUSALS = frozenset({"unsupported_layer_type", "unsupported_geometry"})


def _row(ctx: MigrationContext, item: Mapping[str, Any]) -> Mapping[str, Any]:
    row = ctx.inventory.get(item["id"])
    if row is None:
        raise ItemFailed("the item is not in the inventory the plan was built from")
    if not row.get("url"):
        raise ItemFailed("the inventory has no service URL for the item")
    return row


def _trusted(ctx: MigrationContext, url: str) -> bool:
    """Whether *url* is one of the organization's own services.

    GeoLens forwards the token to the service URL, and an item's URL is
    whatever its owner typed, so the token goes only to the portal's host,
    the organization's ArcGIS Online hosted services, or a host the operator
    named with --trust-service-host.
    """
    parts = urlsplit(url)
    # Always https: --allow-insecure-http covers a test portal, not a token
    # GeoLens would forward in clear text.
    if parts.scheme != "https" or ".." in unquote(parts.path).split("/"):
        return False
    if (parts.hostname or "").lower() in ctx.trusted_hosts:
        return True
    return (
        ctx.portal_info is not None and external_by_url(url, ctx.portal_info) is False
    )


def _auth(ctx: MigrationContext, row: Mapping[str, Any], url: str) -> Any:
    """The credential for a request about a non-public item, or None for a
    public one. ``ItemFailed`` when *url* isn't trusted with the token."""
    if (row.get("sharing") or {}).get("access") == "public":
        return None
    if ctx.portal is None:
        raise ItemFailed("the item is not public and the run has no ArcGIS token")
    if not _trusted(ctx, url):
        host = urlsplit(url).hostname or url
        # People paste the suggestion into a shell, so it names no other host.
        advice = (
            f"if it is a federated server, rerun with --trust-service-host {host}"
            if re.fullmatch(r"\w[\w.-]*", host)
            else "its host name can't be used in a command"
        )
        raise ItemFailed(
            f"the service host {host!r} is not one of the organization's servers, "
            f"so the ArcGIS token was not sent; {advice}"
        )
    return ctx.portal.service_auth()


def _send(
    ctx: MigrationContext, row: Mapping[str, Any], url: str, fn: Any, **kwargs: Any
) -> Any:
    """One GeoLens call about the service at *url*, carrying the item's
    credential.

    When the service refuses the token, a token minted from a password is
    renewed and the call retried once; otherwise the run stops so it can
    resume with a fresh token. An instance without a credential store can't
    take any token-bearing import, so that stops the run too.
    """
    body = kwargs.pop("body")
    for attempt in (1, 2):
        auth = _auth(ctx, row, url)
        if auth is not None:
            body.auth = auth
        try:
            return ctx.geolens.call(fn, body=body, **kwargs)
        except GeoLensError as exc:
            if auth is None:
                raise
            detail = exc.detail if isinstance(exc.detail, Mapping) else {}
            if exc.status == 503 and detail.get("code") == _STORE_UNAVAILABLE:
                raise StopRun(f"GeoLens can't take the ArcGIS token: {exc}") from None
            if exc.status != 403 or _TOKEN_REFUSED not in str(exc):
                raise
            if attempt == 1 and ctx.portal is not None and ctx.portal.renew():
                continue
            raise StopRun(
                f"the service refused the ArcGIS token ({exc}); it may have "
                "expired. Rerun with a fresh token to resume."
            ) from None
    raise AssertionError("unreachable")


def _title(base: str, layer: str | None, layer_id: str | None = None) -> str:
    """The dataset title: the item's, then `` - <layer>`` for a service with
    several layers, within GeoLens's title limit. A layer whose title another
    layer of the same service also takes carries `` (<layer id>)`` as well,
    so the catalog can tell the two datasets apart."""
    if layer is None:
        return base[:MAX_TITLE]
    tag = f" ({layer_id})" if layer_id is not None else ""
    suffix = f" - {layer}"[: MAX_TITLE // 2 - len(tag)] + tag
    return base[: MAX_TITLE - len(suffix)] + suffix


def _layer_id(layer: Any) -> str | None:
    layer_id = getattr(layer, "layer_id", None)
    return str(layer_id) if isinstance(layer_id, int | str) else None


def _layer_key(layer: Any) -> str:
    return _layer_id(layer) or str(layer.name)


def _layer_label(layer: Any) -> str:
    title = getattr(layer, "title", None)
    return title if isinstance(title, str) and title else str(layer.name)


def attachment_flags(layers: Any) -> dict[str, bool | None]:
    """Probed layer -> whether it has attachments, None where the service
    doesn't say."""
    flags: dict[str, bool | None] = {}
    for layer in layers:
        value = getattr(layer, "has_attachments", None)
        flags[_layer_key(layer)] = value if isinstance(value, bool) else None
    return flags


def relationship_records(layers: Any) -> dict[str, list[dict[str, Any]]]:
    """Probed layer -> the relationship classes it declares; layers with none
    are left out."""
    found: dict[str, list[dict[str, Any]]] = {}
    for layer in layers:
        declared = getattr(layer, "relationships", None)
        records = []
        for rel in declared if isinstance(declared, list) else []:
            related = getattr(rel, "related_layer_id", None)
            rel_id = getattr(rel, "id", None)
            if isinstance(related, int | str):
                records.append(
                    {
                        "id": rel_id
                        if isinstance(rel_id, int) and not isinstance(rel_id, bool)
                        else None,
                        "name": _text(getattr(rel, "name", None)),
                        "related": str(related),
                        "cardinality": _text(getattr(rel, "cardinality", None)),
                        "role": _text(getattr(rel, "role", None)),
                    }
                )
        if records:
            found[_layer_key(layer)] = records
    return found


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def importable_layers(probe: Any) -> tuple[list[Any], list[str], list[str]]:
    """The probed layers to import, a note for each one left out, and those of
    the notes that are data left behind: every left-out layer but a group
    layer, which holds no data of its own."""
    layers = list(probe.layers)
    selected = probe.selected_layer_id
    if isinstance(selected, int | str):
        layers = [layer for layer in layers if str(layer.layer_id) == str(selected)]
    reasons = [(layer, _importable(layer)) for layer in layers]
    notes = [reason for _layer, reason in reasons if reason]
    lost = [
        reason
        for layer, reason in reasons
        if reason and getattr(layer, "source_layer_type", None) != GROUP_LAYER
    ]
    return [layer for layer, reason in reasons if reason is None], notes, lost


def _titles(base: str, layers: list[tuple[str, str | None]]) -> list[str]:
    """The dataset title for each (label, layer id) of a service's layers, in
    order.

    Layers that would share a title get their layer id added, checked
    against the final titles: a layer already named like another layer's
    tagged title is tagged too, so every layer ends up told apart (layer
    ids are unique within a service). A layer with no id is tagged with its
    1-based position, as ``#2``, which no numeric layer id can match.
    """
    labels = [label if len(layers) > 1 else None for label, _layer in layers]
    titles = [_title(base, label) for label in labels]
    tagged = [False] * len(layers)
    while True:
        shared = {title for title in titles if titles.count(title) > 1}
        if not shared:
            return titles
        moved = False
        for i, (label, layer_id) in enumerate(layers):
            if titles[i] in shared and not tagged[i]:
                titles[i] = _title(base, label, layer_id or f"#{i + 1}")
                tagged[i] = True
                moved = True
        if not moved:
            return titles


def _importable(layer: Any) -> str | None:
    """Why *layer* is not imported, or None."""
    if getattr(layer, "importable", True) is not False:
        return None
    kind = getattr(layer, "source_layer_type", None)
    kind = kind if isinstance(kind, str) else "this kind of"
    return f"{_layer_label(layer)}: {kind} layer, not imported"


class _JobEnded(ItemFailed):
    """The ingest job finished without a dataset."""


class _JobGone(ItemFailed):
    """GeoLens no longer has the ingest job (expired or purged)."""


def _wait_for_dataset(ctx: MigrationContext, job_id: UUID, title: str) -> str:
    from geolens.api.admin import get_job_status_jobs_job_id_get as get_job

    deadline = ctx.clock() + JOB_TIMEOUT
    status = "pending"
    while True:
        try:
            # A slow status read is retried until the deadline rather than
            # ending the run.
            job = poll_until(
                lambda: ctx.geolens.call(
                    get_job.sync_detailed, job_id=job_id, reraise_timeout=True
                ),
                deadline=deadline,
                interval=JOB_POLL_INTERVAL,
                sleep=ctx.sleep,
                monotonic=ctx.clock,
            )
        except PollDeadlineExceeded:
            job = None
        if job is not None:
            if job.dataset_id:
                return str(job.dataset_id)
            status = job.status
            if status in _JOB_FAILED or status == "complete":
                reason = job.error_message or f"the import job ended {status}"
                raise _JobEnded(f"{title}: {reason}")
        if job is None or ctx.clock() >= deadline:
            raise ItemFailed(
                f"{title}: the import job {job_id} was still {status} after "
                f"{JOB_TIMEOUT:g} s; rerun once it finishes"
            )
        ctx.sleep(JOB_POLL_INTERVAL)


class _LayerRefused(Exception):
    """GeoLens refused the layer for good; the message is the report note."""


def _permanent_refusal(exc: GeoLensError) -> str | None:
    """The server's reason when *exc* is a 422 refusal no rerun can change."""
    detail = exc.detail if isinstance(exc.detail, Mapping) else {}
    if exc.status != 422 or detail.get("code") not in PERMANENT_REFUSALS:
        return None
    message = detail.get("message")
    return message.rstrip(".") if isinstance(message, str) and message else None


def _existing_dataset(exc: GeoLensError) -> str | None:
    detail = exc.detail if isinstance(exc.detail, Mapping) else {}
    if exc.status == 409 and detail.get("code") == "duplicate_source":
        existing = detail.get("existing_dataset_id")
        return str(existing) if existing else None
    return None


def _import_layer(
    ctx: MigrationContext,
    row: Mapping[str, Any],
    probe: Any,
    layer: Any,
    title: str,
    visibility: str,
    entry: ItemState,
) -> bool:
    """Import one layer; True when GeoLens already had it.

    A job a previous run committed for the layer is waited for instead of
    importing the layer again; only a job that ended without a dataset is
    replaced. ``_LayerRefused`` when the preview refuses the layer for good.
    """
    from geolens.api.datasets import (
        preview_service_layer_services_preview_post as preview,
    )
    from geolens.models.service_preview_request import ServicePreviewRequest

    key = _layer_key(layer)
    title_visibility = _commit_body(title, visibility)
    recorded = entry.layer_jobs.get(key)
    if recorded:
        dataset = _finish_job(ctx, row, probe, UUID(recorded), title_visibility)
        del entry.layer_jobs[key]
        if dataset is not None:
            # Recorded first, so a write refused below is refused again on a
            # rerun instead of the layer being previewed as a stranger's.
            entry.layer_datasets[key] = dataset
            entry.dataset_ids = list(dict.fromkeys(entry.layer_datasets.values()))
            ctx.save()
            # The commit that made it may predate an edit of the plan.
            _apply_target(ctx, entry, dataset, title_visibility)
            return False
        ctx.save()

    request = ServicePreviewRequest(
        url=probe.url,
        service_type=probe.service_type,
        layer_name=str(layer.name),
        layer_title=_layer_label(layer),
        layer_id=layer.layer_id if isinstance(layer.layer_id, int | str) else None,
        object_id_field=layer.object_id_field
        if isinstance(layer.object_id_field, str)
        else None,
        **_item_link(ctx, row["id"]),
    )
    try:
        with long_request_timeout(ctx.geolens.client):
            previewed = _send(ctx, row, probe.url, preview.sync_detailed, body=request)
    except GeoLensError as exc:
        existing = _existing_dataset(exc)
        refusal = _permanent_refusal(exc)
        if refusal is not None:
            raise _LayerRefused(
                f"{_layer_label(layer)}: {refusal}; layer not imported"
            ) from None
        if existing is None:
            raise ItemFailed(f"{title}: preview failed, {exc}") from None
        _apply_target(
            ctx, entry, existing, title_visibility, adopt=existing not in entry.reused
        )
        # One this item may not write was left unread.
        if existing not in entry.reused:
            entry.reused.append(existing)
        entry.layer_datasets[key] = existing
        return True
    # Recorded before the commit is sent: if its answer is lost, a rerun
    # finds this job rather than importing the layer a second time.
    entry.job_ids.append(str(previewed.job_id))
    entry.layer_jobs[key] = str(previewed.job_id)
    ctx.save()
    _commit(ctx, row, probe, previewed.job_id, title_visibility)
    dataset = _wait_for_dataset(ctx, previewed.job_id, title)
    _record_target(entry, dataset, title, visibility)
    entry.layer_datasets[key] = dataset
    del entry.layer_jobs[key]
    return False


def _planned(
    ctx: MigrationContext, item: Mapping[str, Any], row: Mapping[str, Any]
) -> tuple[Any, list[Any], list[str], list[str], list[str]]:
    """Probe the item's service: the probe, the layers to import, the notes
    and data-loss notes of those left out, and each layer's dataset title.
    ``ItemFailed`` before any write when a title or layer name holds a
    credential the run was given."""
    from geolens.api.datasets import probe_service_url_services_probe_post as probe_api
    from geolens.models.probe_request import ProbeRequest

    probe = ctx.probes.get((item["id"], row["url"]))
    if probe is None:
        try:
            with long_request_timeout(ctx.geolens.client):
                probe = _send(
                    ctx,
                    row,
                    row["url"],
                    probe_api.sync_detailed,
                    body=ProbeRequest(url=row["url"]),
                )
        except GeoLensError as exc:
            raise ItemFailed(f"probe failed, {exc}") from None
        ctx.probes[(item["id"], row["url"])] = probe
    base = item["target"]["title"] or item["title"]
    wanted, notes, left_behind = importable_layers(probe)
    titles = _titles(
        base, [(_layer_label(layer), _layer_id(layer)) for layer in wanted]
    )
    refuse_credentials(
        ctx,
        {
            "title": [base, *titles],
            "layer_name": [
                [str(layer.name), _layer_label(layer), _layer_key(layer)]
                for layer in wanted
            ],
        },
    )
    return probe, wanted, notes, left_behind, titles


def settle_jobs(
    ctx: MigrationContext, item: Mapping[str, Any], entry: ItemState
) -> None:
    """Wait for each import job an earlier run of *item* left pending and
    record its dataset, so items over the same service see what it holds
    before they borrow. A job that ended without a dataset is dropped and the
    item's own run imports that layer again. *item* carries the sharing
    target its owner resolves to; a commit that never landed is sent with it
    and the layer's title, as the import sends them."""
    row = _row(ctx, item)
    if not entry.layer_jobs or entry.service_url not in (None, row["url"]):
        return
    probe, wanted, _notes, _left, titles = _planned(ctx, item, row)
    title_of = {_layer_key(layer): t for layer, t in zip(wanted, titles)}
    base = item["target"]["title"] or item["title"]
    for key, job in list(entry.layer_jobs.items()):
        body = _commit_body(title_of.get(key, base), item["target"]["visibility"])
        dataset = _finish_job(ctx, row, probe, UUID(job), body)
        del entry.layer_jobs[key]
        if dataset is not None:
            entry.layer_datasets[key] = dataset
            entry.dataset_ids = list(dict.fromkeys(entry.layer_datasets.values()))
        ctx.save()


def _borrow(
    ctx: MigrationContext, item: Mapping[str, Any], entry: ItemState, key: str
) -> str | None:
    """Record *key* as borrowed when another item owns that layer of the
    service: one whose state records its dataset, else the item the plan
    picks. None when this item owns it; else why the layer isn't imported
    yet, or "" once it is borrowed; ``_LayerRefused`` when its owner's preview
    refused it for good. Nothing is previewed for a borrowed layer, so GeoLens
    never holds a second copy of it."""
    layers = ctx.shared_layers
    service = layers.service_of(item["id"], entry) if layers else None
    if service is None:
        return None
    held = dict(
        (other, dataset)
        for other, dataset in layers.holders(ctx.items, service, key)
        if other != item["id"]
    )
    gone = {o: d for o, d in held.items() if not migrated(layers.items.get(o))}
    if gone and len(gone) == len(held):
        # Only items the plan no longer migrates hold it: none is promoted.
        owner_id, dataset = next(iter(gone.items()))
        return gone_note(owner_id, f"dataset {dataset}" if dataset else f"layer {key}")
    owner_id = layers.owner(ctx.items, item["id"], key)
    if owner_id == item["id"]:
        return None
    dataset = held.get(owner_id)
    owner_state = ctx.items.get(owner_id)
    owner_url = (ctx.inventory.get(owner_id) or {}).get("url")
    refused = owner_state.refusals(owner_url).get(key) if owner_state else None
    if dataset is None and refused:
        # The owner's preview refused the layer for good; waiting can't help.
        raise _LayerRefused(refused["reason"])
    if dataset is None:
        return (
            f"layer {key} belongs to item {owner_id} over the same service, which "
            "hasn't imported it yet; a run after that item imports it reuses its "
            "dataset"
        )
    entry.shared[key] = dataset
    return ""


def _shared_notes(
    ctx: MigrationContext, item: Mapping[str, Any], entry: ItemState
) -> tuple[list[str], list[str]]:
    """The report notes of the layers *item* borrows, and why any of them is
    no longer kept up to date by its owner."""
    notes: list[str] = []
    problems: list[str] = []
    layers = ctx.shared_layers
    owners: dict[str, Mapping[str, Any] | None] = {}
    for key, dataset in entry.shared.items():
        service = layers.service_of(item["id"], entry) if layers else None
        held = (
            [o for o, d in layers.holders(ctx.items, service, key) if d == dataset]
            if layers and service
            else []
        )
        owner_id = layers.preferred(held) if held else None
        owner = layers.items.get(owner_id) if layers and owner_id else None
        if owner_id is not None and not migrated(owner):
            problems.append(gone_note(owner_id, f"dataset {dataset}"))
            continue
        owners[dataset] = owner
    for dataset, owner in owners.items():
        notes.append(reuse_note(owner, dataset))
    for owner in {o["id"]: o for o in owners.values() if o}.values():
        if wider := wider_note(item, owner):
            notes.append(wider)
    return notes, problems


# GeoLens's refusal to narrow a dataset that its owner's shared maps show.
_SHARED_MAPS = "dataset is used in shared maps: "


def _shared_map_names(detail: Any) -> str | None:
    """The shared maps a 422 names, or None when it names none.

    Reads the code and the list, never the sentence, so rewording the
    message keeps the guidance. An older server sends only the sentence,
    so its tail is the fallback; a coded refusal without a usable list
    still counts, with an empty string.
    """
    if isinstance(detail, Mapping) and detail.get("code") == "dataset_in_shared_maps":
        maps = detail.get("shared_maps")
        if isinstance(maps, list):
            names = [
                entry["name"]
                for entry in maps
                if isinstance(entry, Mapping) and isinstance(entry.get("name"), str)
            ]
            if names:
                return ", ".join(names)
        message = detail.get("message")
        if isinstance(message, str) and _SHARED_MAPS in message:
            return message.split(_SHARED_MAPS, 1)[1]
        return ""
    if isinstance(detail, str) and _SHARED_MAPS in detail:
        return detail.split(_SHARED_MAPS, 1)[1]
    return None


def _commit_body(title: str, visibility: str) -> Any:
    from geolens.models.commit_request import CommitRequest

    return CommitRequest(title=title, visibility=visibility)


def _item_link(ctx: MigrationContext, item_id: str) -> dict[str, str]:
    """The fields a dataset links back to its portal item with."""
    return {"item_id": item_id, "portal_url": ctx.portal_root}


def _record_target(
    entry: ItemState, dataset: str, title: str | None, visibility: str | None
) -> None:
    """Record *title* and *visibility* as the ones this command gave
    *dataset*; None leaves that record as it is."""
    if title is not None:
        entry.title_baseline[dataset] = {"title": _nfc(title)}
    if visibility is not None:
        entry.visibility[dataset] = visibility


def _nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def _apply_target(
    ctx: MigrationContext,
    entry: ItemState,
    dataset: str,
    target: Any,
    *,
    adopt: bool = False,
) -> None:
    """Give a dataset GeoLens already held the plan's title and visibility,
    which a fresh import would have received at commit. A dataset an earlier
    attempt handed to its owner, which has a recorded last update, is left.

    One this command imported is refused when somebody else wrote it last, so
    this write doesn't make their edit the operator's. A reused dataset
    predates the migration, and *adopt*, its first adoption, takes what it
    holds then as its owner's from before: that is recorded once it is read
    and before the write, so a retry after a refused write still replaces it.

    Otherwise each of the two is written only over the value this command
    last gave it (``entry.title_baseline``, ``entry.visibility``): any other
    was set in GeoLens, whoever by, and is kept, even when the plan has come
    to match it, and noted when it differs from the plan's. The visibility a
    dataset nobody has written since its import holds counts as the
    import's.
    """
    if dataset in entry.last_update or not writable(ctx, entry, [dataset]):
        return
    from geolens.api.datasets import get_single_dataset_datasets_dataset_id_get as get
    from geolens.api.datasets import (
        update_dataset_metadata_datasets_dataset_id_patch as patch_dataset,
    )
    from geolens.models.dataset_meta import DatasetMeta

    try:
        read = ctx.geolens.call(get.sync_detailed, dataset_id=UUID(dataset))
        held = _nfc(read.title)
        shown = getattr(read.visibility, "value", read.visibility)
        if adopt:
            entry.reused.append(dataset)
            _record_target(entry, dataset, held, shown)
        elif dataset not in entry.reused:
            if not operator_or_nobody_wrote_last(ctx, read):
                raise changed_before_handover(dataset)
            if wrote_last(read) is None:
                # Nobody has written it since its import, so it still holds
                # the visibility the import gave it, which a fan-out or a
                # commit whose answer was lost left unrecorded.
                entry.visibility.setdefault(dataset, shown)
        ours = held == entry.title_baseline.get(dataset, {}).get("title")
        ours_visibility = shown == entry.visibility.get(dataset)
        if ours or ours_visibility:
            ctx.geolens.write(
                patch_dataset.sync_detailed,
                during=(
                    f"the plan's title and visibility were written to dataset {dataset}"
                ),
                dataset_id=UUID(dataset),
                body=DatasetMeta(
                    **({"title": target.title} if ours else {}),
                    **({"visibility": target.visibility} if ours_visibility else {}),
                    expected_updated_at=read.updated_at,
                ),
            )
        _record_target(
            entry,
            dataset,
            target.title if ours else None,
            target.visibility if ours_visibility else None,
        )
        kept = []
        if not ours and held != _nfc(target.title):
            entry.title_baseline.setdefault(dataset, {})
            kept.append(
                f"kept the title dataset {dataset} has in GeoLens, not the plan's"
            )
        if not ours_visibility and shown != target.visibility:
            kept.append(kept_visibility_note(dataset))
        for note in kept:
            ctx.kept_notes.append(note)
            # Saved with the item even when a later step fails.
            if note not in entry.notes:
                entry.notes.append(note)
        ctx.save()
    except GeoLensError as exc:
        maps = _shared_map_names(exc.detail) if exc.status == 422 else None
        if maps is not None:
            shown = f": {maps}" if maps else ""
            current = getattr(read.visibility, "value", read.visibility)
            raise ItemFailed(
                f"{target.title}: GeoLens won't make dataset {dataset} "
                f"{target.visibility} while shared maps show it{shown}. Unshare "
                "those maps, or set the item's target.visibility in the plan to "
                f"{current}"
            ) from None
        raise ItemFailed(
            f"{target.title}: updating the existing dataset failed, {exc}"
        ) from None


def _commit(
    ctx: MigrationContext,
    row: Mapping[str, Any],
    probe: Any,
    job_id: UUID,
    body: Any,
) -> None:
    """Commit a previewed job; a job that was committed already is fine."""
    from geolens.api.datasets import commit_import_ingest_commit_job_id_post as commit

    try:
        _send(
            ctx,
            row,
            probe.url,
            commit.sync_detailed,
            job_id=job_id,
            body=body,
            expected=202,
            uncertain=(
                f'The import of "{body.title}" may have started as job {job_id}. '
                "Check that job in GeoLens, or run the same command again, which "
                "follows it."
            ),
        )
    except GeoLensError as exc:
        if exc.status in (400, 409) and _ALREADY_COMMITTED in str(exc):
            return
        if exc.status == 404:
            raise _JobGone(f"{body.title}: the import job {job_id} is gone") from None
        raise ItemFailed(f"{body.title}: commit failed, {exc}") from None


def _finish_job(
    ctx: MigrationContext,
    row: Mapping[str, Any],
    probe: Any,
    job_id: UUID,
    body: Any,
) -> str | None:
    """The dataset of a job a previous run recorded, or None when the layer
    must be imported afresh.

    The earlier run may have stopped before or after its commit landed, so the
    commit is sent again (GeoLens answers "already processed" for a committed
    job), then the job is waited for. A job that ended without a dataset, or
    that GeoLens no longer has, is replaced.
    """
    try:
        _commit(ctx, row, probe, job_id, body)
        return _wait_for_dataset(ctx, job_id, body.title)
    except (_JobEnded, _JobGone):
        return None
    except GeoLensError as exc:
        if exc.status == 404:
            return None
        raise ItemFailed(f"{body.title}: {exc}") from None


def _redacted(ctx: MigrationContext, notes: list[str]) -> list[str]:
    """The notes with the run's secrets replaced, so the persisted import pass
    holds none. The redactor only: no truncation, unlike the item notes' clean."""
    return [ctx.redact(note) for note in notes]


def _import_recorded(entry: ItemState | None, url: str | None) -> bool:
    """Whether *entry* records a finished import pass for the service at *url*,
    which a rerun resumes without reading the source again. The startup
    credential check shares this predicate, so a rerun it spares never asks for
    an ArcGIS credential."""
    return (
        bool(url)
        and entry is not None
        and entry.import_pass is not None
        and entry.service_url == url
    )


def _resume_import(
    ctx: MigrationContext, item: Mapping[str, Any], entry: ItemState
) -> ItemResult:
    """The import answer for a rerun of a pass the state recorded: give every
    recorded dataset the plan's current title and visibility, exactly as a
    fresh rerun would, without reading the source. The item-metadata, keyword
    and ownership-transfer steps follow in `_migrate_one` against the recorded
    dataset ids.
    """
    recorded = entry.import_pass["layers"]
    base = item["target"]["title"] or item["title"]
    visibility = item["target"]["visibility"]
    if not recorded:
        return ItemResult(notes=[*entry.import_pass["notes"], _NO_LAYER_NOTE])
    # A pass saved before layer notes existed never recorded whether the layer's
    # properties were read, so each of its layers gets the unknown note.
    for key, rec in recorded.items():
        if key not in entry.layer_notes and key not in entry.shared:
            label = label_for(rec["label"], rec["layer_id"], ctx.redact)
            note = _redacted(ctx, [unread_note_for(label)])[0][:MAX_ERROR_CHARS]
            entry.layer_notes[key] = []
            entry.layers_unread[key] = [note]
            entry.import_pass["notes"] = [*entry.import_pass["notes"], note]
    for key, title in recorded_titles(base, entry, entry.service_url).items():
        if key in entry.layer_datasets:
            _apply_target(
                ctx, entry, entry.layer_datasets[key], _commit_body(title, visibility)
            )
    shared_notes, gone = _shared_notes(ctx, item, entry)
    if gone:
        raise ItemFailed("; ".join(gone))
    return ItemResult(
        status=DONE if entry.layer_datasets else EXISTS,
        notes=[*entry.import_pass["notes"], *shared_notes],
    )


def forget_other_service(entry: ItemState, url: str | None) -> None:
    """Drop the refusals recorded for another service once the item's URL
    names a new one: layer keys are per service, so they'd hide its layers."""
    if entry.service_url in (None, url) or not entry.refused_layers:
        return
    reasons = {refused["reason"] for refused in entry.refused_layers.values()}
    entry.left_behind = [r for r in entry.left_behind if r not in reasons]
    entry.refused_layers = {}


def backfill_named_beside(entry: ItemState, url: str | None) -> None:
    """Fill in ``named_beside`` for a pass saved without it, from the refusals
    still held, so it must run before a refresh prunes any of them."""
    if entry.import_pass is not None and "named_beside" not in entry.import_pass:
        entry.import_pass["named_beside"] = {
            key: {"label": r["label"], "layer_id": r["layer_id"]}
            for key, r in entry.refusals(url).items()
        }


def recorded_titles(base: str, entry: ItemState, url: str | None) -> dict[str, str]:
    """Layer key -> dataset title for each layer of the recorded import pass,
    named beside the refused layers the import pass recorded, so a refusal
    dropped later leaves the titles alone. A pass saved before that record
    existed uses the layers refused on the service at *url*."""
    pass_ = entry.import_pass or {}
    recorded = pass_.get("layers") or {}
    named = {**recorded}
    beside = pass_["named_beside"] if "named_beside" in pass_ else entry.refusals(url)
    for key, refused in beside.items():
        named.setdefault(key, refused)
    titles = _titles(base, [(r["label"], r["layer_id"]) for r in named.values()])
    return {key: title for key, title in zip(named, titles) if key in recorded}


def layer_report(ctx: MigrationContext, entry: ItemState, layer: Any) -> list[str]:
    """Record and return the layer's property notes: the losses recorded when it
    was imported plus what this probe states, or one note saying they weren't
    read when nothing was ever read."""
    key = _layer_key(layer)
    real = list(entry.layer_notes.get(key, []))
    if not unread(layer):
        real += _redacted(ctx, property_notes([layer], ctx.redact))
        entry.layers_unread.pop(key, None)
    real = [n[:MAX_ERROR_CHARS] for n in dict.fromkeys(real)]
    entry.layer_notes[key] = real
    if unread(layer) and not real:
        entry.layers_unread[key] = [
            _redacted(ctx, [unread_note(layer, ctx.redact)])[0][:MAX_ERROR_CHARS]
        ]
    return [*real, *entry.layers_unread.get(key, [])]


def import_layers(
    ctx: MigrationContext, item: Mapping[str, Any], entry: ItemState
) -> ItemResult:
    """Import the item's feature layers and tables, one dataset each.

    Layers a previous run imported are not imported again. A layer another
    plan item over the same service owns is borrowed: never previewed or
    written (arcgis_migrate_shared). A layer GeoLens already holds for the
    operator (409 ``duplicate_source``) is reused. The item is ``exists`` when
    GeoLens already held every layer. A rerun of an item whose import stage
    finished resumes from the recorded datasets without probing the service
    again.
    """
    row = _row(ctx, item)
    forget_other_service(entry, row["url"])
    if _import_recorded(entry, row["url"]):
        return _resume_import(ctx, item, entry)
    probe, wanted, notes, left_behind, titles = _planned(ctx, item, row)
    # A fresh pass replaces anything a previous one recorded, so a pass that
    # stops part way leaves nothing to resume from.
    entry.import_pass = None
    entry.refused_layers = {}
    if entry.service_url not in (None, row["url"]):
        # Only once the new service answered: a typo'd URL must not drop the
        # pins of the service the item still belongs to. A layer id from the
        # old service could match one of the new service's.
        entry.layer_datasets.clear()
        entry.layer_notes.clear()
        entry.layers_unread.clear()
        entry.layer_jobs.clear()
        entry.dataset_ids.clear()
        entry.shared.clear()
    entry.service_url = row["url"]
    entry.left_behind = _redacted(ctx, left_behind)
    entry.attachments = attachment_flags(wanted)
    entry.pass_layers = [_layer_key(layer) for layer in wanted]
    entry.relationships = relationship_records(wanted)
    if not wanted:
        entry.import_pass = {"notes": _redacted(ctx, notes), "layers": {}}
        # Done rather than skipped: the refresh pass probes a finished item on
        # a later run, and that probe reports a layer added later.
        return ItemResult(notes=[*notes, _NO_LAYER_NOTE])

    found = 0
    refused = entry.refused_layers
    waiting: list[str] = []
    for layer, title in zip(wanted, titles):
        key = _layer_key(layer)
        pinned = entry.layer_datasets.get(key)
        if pinned:
            notes += layer_report(ctx, entry, layer)
            # The plan may have been edited since that layer was imported.
            target = _commit_body(title, item["target"]["visibility"])
            _apply_target(ctx, entry, pinned, target)
            continue
        # Already borrowed, or this item's own import job is pending.
        decided = key in entry.shared or key in entry.layer_jobs
        try:
            if not decided and (why := _borrow(ctx, item, entry, key)):
                waiting.append(why)
                continue
            if key in entry.shared:
                # The owning item reports the layer's properties.
                entry.layer_notes.pop(key, None)
                entry.layers_unread.pop(key, None)
                found += 1
                continue
            # Saved with the pending job and the pin, so a retry that can't read
            # the layer's properties again still reports them.
            notes += layer_report(ctx, entry, layer)
            found += _import_layer(
                ctx, row, probe, layer, title, item["target"]["visibility"], entry
            )
        except _LayerRefused as exc:
            # On the entry at once, so a later layer's failure keeps it.
            reason = ctx.redact(str(exc))
            refused[key] = {
                "label": _layer_label(layer),
                "layer_id": _layer_id(layer),
                "reason": reason,
            }
            entry.left_behind.append(reason)
            # Nothing of the layer arrives: no property note, read or unread.
            dropped = {
                *entry.layer_notes.pop(key, []),
                *entry.layers_unread.pop(key, []),
            }
            notes = [n for n in notes if n not in dropped]
            ctx.save()
            continue
        entry.dataset_ids = list(dict.fromkeys(entry.layer_datasets.values()))
        ctx.save()
    # A layer pinned by an earlier attempt adds no import above.
    entry.dataset_ids = list(dict.fromkeys(entry.layer_datasets.values()))
    shared_notes, gone = _shared_notes(ctx, item, entry)
    if waiting or gone:
        ctx.save()
        raise ItemFailed("; ".join([*waiting, *gone]))
    # Another item's dataset carries that item's follow-ups, not this one's.
    entry.attachments = {
        k: v for k, v in entry.attachments.items() if k not in entry.shared
    }
    entry.relationships = {
        k: v for k, v in entry.relationships.items() if k not in entry.shared
    }
    reasons = [r["reason"] for r in refused.values()]
    imported = [layer for layer in wanted if _layer_key(layer) not in refused]
    if not imported:
        # Left without an import pass, so a rerun previews the layers again.
        return ItemResult(status=SKIPPED, notes=[*notes, *reasons])
    entry.import_pass = {
        "notes": [*_redacted(ctx, notes), *reasons],
        "layers": {
            _layer_key(layer): {
                "label": _layer_label(layer),
                "layer_id": _layer_id(layer),
            }
            for layer in imported
        },
        "named_beside": {
            key: {"label": r["label"], "layer_id": r["layer_id"]}
            for key, r in refused.items()
        },
    }
    status = EXISTS if found == len(imported) and not refused else DONE
    return ItemResult(status=status, notes=[*notes, *reasons, *shared_notes])
