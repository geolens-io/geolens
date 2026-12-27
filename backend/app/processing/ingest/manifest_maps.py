"""The maps section of a version 2 manifest.

Map checks and writes live in the catalog and run through ``ProcessingPort``;
this module resolves the layers' dataset keys and reports one result per map.
"""

from __future__ import annotations

import uuid
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Sequence,
)
from contextlib import asynccontextmanager
from typing import Any

import structlog
from fastapi import Request
from sqlalchemy import desc, exists, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.identity import Identity
from app.core.processing_port import (
    DATASET_UNAVAILABLE,
    MINTED_SHARE_KEY,
    EntrySharing,
    NarrowsManifestMaps,
    PendingManifestDataset,
    withholding_share_links,
)
from app.platform.extensions import get_processing_port
from app.platform.jobs.in_flight import datasets_with_jobs_in_flight
from app.platform.jobs.models import ACTIVE_STATUSES, IngestJob
from app.processing.ingest.manifest_schemas import (
    ManifestApplyEntryResult,
    ManifestApplyRequest,
    ManifestDataset,
    ManifestMap,
    ManifestMapResult,
    ManifestMessage,
)
from app.processing.ingest.manifest_sources import (
    intended_status,
    published_title,
)
from app.processing.ingest.manifest_share_links import (
    ShareOriginUnavailable,
    minted_share_links,
    share_base_url,
)

DATASET_NOT_READY = "A052"
OTHER_REFUSAL = "A099"

MAPS_CHECK_FAILED = "The maps could not be checked. Try again."
# The entries that change their dataset: a queued or held job whose dataset
# isn't yet the one the publish describes. A completed skip changes nothing.
_CHANGING_ACTIONS = frozenset({"create", "update", "blocked"})

log = structlog.get_logger()


async def ready_manifest_dataset_ids(
    db: AsyncSession, keys: Iterable[str]
) -> dict[str, uuid.UUID]:
    """The dataset each key names once its jobs have settled, in one query.

    The same pick as the dataset apply's own lookup of a key, the newest
    completed job whose dataset still exists, for a key with no job pending
    or running. A key with a job in flight names a dataset that job may
    still replace, and a key with no completed job names none; both are left
    out. A failed or cancelled replacement leaves the dataset the key named.
    """
    wanted = sorted(set(keys))
    if not wanted:
        return {}
    Dataset = get_processing_port().get_dataset_orm_class()
    key = IngestJob.user_metadata["manifest_key"].astext
    InFlight = aliased(IngestJob)
    in_flight = exists().where(
        InFlight.status.in_(ACTIVE_STATUSES),
        InFlight.user_metadata["manifest_key"].astext == key,
    )
    rows = await db.execute(
        select(key, IngestJob.dataset_id)
        .join(Dataset, IngestJob.dataset_id == Dataset.id)
        .where(IngestJob.status == "complete", key.in_(wanted), ~in_flight)
        .distinct(key)
        .order_by(key, desc(IngestJob.completed_at), desc(IngestJob.created_at))
    )
    return {row[0]: row[1] for row in rows}


def planned_publication(
    dataset: ManifestDataset, result: ManifestApplyEntryResult
) -> PendingManifestDataset:
    """The visibility (None keeps the dataset's), status and groups (None
    keeps the dataset's) an entry that didn't fail publishes: what it
    decided, which a refused public, a publish key's refused widening or a
    group held back or left off changed from what it asked for. An entry
    that names no status decided the dataset's own."""
    record_status = result.decided_status or intended_status(dataset)
    if not result.decided:
        # Its own ids aren't filtered by what the caller may grant, so the
        # dataset is judged on the groups it has.
        return PendingManifestDataset(
            dataset.visibility, record_status, published_title(dataset)
        )
    return PendingManifestDataset(
        result.decided_visibility,
        record_status,
        published_title(dataset),
        result.planned_group_ids,
        result.role_granted,
    )


def _failed(map_key: str, message: str) -> ManifestMapResult:
    return ManifestMapResult(
        map_key=map_key,
        action="error",
        messages=[
            ManifestMessage(code=OTHER_REFUSAL, severity="error", message=message)
        ],
    )


async def _share_base_url(db: AsyncSession, http_request: Request | None) -> str | None:
    try:
        async with db.begin_nested():
            return await share_base_url(db, http_request)
    except ShareOriginUnavailable:
        log.info("manifest_share_origin_unknown")
        return None
    except Exception:  # broad: only a map that would mint a share link needs it
        log.warning("manifest_share_base_url_failed", exc_info=True)
        return None


def _map_result(result: dict, app_url: str | None) -> ManifestMapResult:
    minted = result.pop(MINTED_SHARE_KEY, None)
    map_result = ManifestMapResult.model_validate(result)
    if minted is not None and app_url is not None:
        map_result._minted_links = minted_share_links(
            app_url, map_result.map_id, minted["token"], minted["title"]
        )
    return map_result


def _ip_address(http_request: Request | None) -> str | None:
    if http_request is None or http_request.client is None:
        return None
    return http_request.client.host


@asynccontextmanager
async def maps_narrowed_first(
    db: AsyncSession,
    request: ManifestApplyRequest,
    user: Identity,
    http_request: Request,
    publishable: Callable[[], Awaitable[Collection[str]]],
) -> AsyncIterator[dict[str, dict[str, Any]]]:
    """Run the dataset entries inside the block, once the maps the publish
    takes readers away from have lost them: a dataset can't be narrowed while
    a shared map still shows it to the readers it would lose. A dry run judges
    the entries as if they had. ``publishable`` runs the publish dry and
    returns the keys of the maps it would write, the only ones that lose
    readers here. Yields a dict that holds, after the block, by map key what
    to tell a map whose own publish then writes nothing
    (``note_maps_narrowed_first``).

    An entry whose key has a job in flight changes nothing yet, so it moves
    no map."""
    port = get_processing_port()
    named = {
        dataset.key: dataset
        for dataset in request.datasets
        if not dataset.create_only
        and (dataset.visibility is not None or dataset.groups is not None)
    }
    if (
        request.manifest_version != "2"
        or not request.maps
        or not named
        or not isinstance(port, NarrowsManifestMaps)
    ):
        yield {}
        return
    ready = await ready_manifest_dataset_ids(db, named)
    entries = {
        dataset_id: EntrySharing(
            named[key].visibility,
            None if named[key].groups is None else tuple(named[key].groups),
        )
        for key, dataset_id in ready.items()
    }
    if not entries:
        yield {}
        return
    async with port.maps_narrowed_first(
        db,
        request.maps,
        user,
        entries,
        publishable=publishable,
        dry_run=request.dry_run,
        ip_address=_ip_address(http_request),
    ) as notes:
        yield notes


def note_maps_narrowed_first(
    maps: Iterable[ManifestMapResult] | None, notes: dict[str, dict[str, Any]]
) -> None:
    """Tell a map in error that its sharing changed all the same."""
    for result in maps or ():
        if result.action == "error" and result.map_key in notes:
            result.messages.append(
                ManifestMessage.model_validate(notes[result.map_key])
            )


def _name_failed_datasets(
    maps: Sequence[ManifestMap],
    results: Sequence[ManifestMapResult],
    failed_keys: set[str],
) -> None:
    """Reword A052 on a layer that names the dataset of an entry that failed
    in this request: waiting for a job won't help it. A layer that names a
    dataset by id keeps the general answer, which says nothing about what a
    key belongs to."""
    for entry, result in zip(maps, results, strict=True):
        named = {layer.key: layer.dataset_key for layer in entry.layers}
        for message in result.messages:
            if (
                message.code == DATASET_NOT_READY
                and named.get(message.layer) in failed_keys
                and message.message.endswith(DATASET_UNAVAILABLE)
            ):
                label = message.message.removesuffix(DATASET_UNAVAILABLE)
                message.message = f"{label}: its dataset couldn't be published."
                message.fix = "See the dataset's own message, then publish again."


async def run_manifest_maps(
    db: AsyncSession,
    request: ManifestApplyRequest,
    user: Identity,
    dataset_results: Sequence[ManifestApplyEntryResult],
    http_request: Request | None = None,
) -> list[ManifestMapResult] | None:
    """One result per map, or None for a version 1 request.

    ``dataset_results`` are this request's dataset outcomes. A dry run
    answers for the whole publish, datasets first and maps once their jobs
    finish: a layer may name, by key or by id, the dataset of an entry that
    changes it, and the map's visibility and its readers' access to the
    layer are judged on what that entry publishes. An apply writes a layer
    only on the dataset the publish describes, so a layer on the dataset of
    an entry this request created, replaced, held or failed, or on a dataset
    with a job still in flight, answers A052. A completed skip changes
    nothing, so both runs judge its dataset as it is, and an apply judges
    the dataset of an entry whose sharing it published itself as it is now.

    An apply commits each map on its own; whatever is left open, a dry run
    entirely, is rolled back.
    """
    if request.manifest_version != "2":
        return None
    maps = request.maps or []
    if not maps:
        return []
    try:
        layers = [layer for entry in maps for layer in entry.layers]
        # The entries' own keys too: a skip settles only when its key does,
        # whichever way the layers name its dataset.
        ready = await ready_manifest_dataset_ids(
            db,
            [
                *(layer.dataset_key for layer in layers if layer.dataset_key),
                *(r.dataset_key for r in dataset_results),
            ],
        )
        entries = {dataset.key: dataset for dataset in request.datasets}
        # A skip onto a job still in flight publishes when that job does.
        changing = [
            r
            for r in dataset_results
            if r.dataset_key in entries
            and not r.settled
            and (
                r.action in _CHANGING_ACTIONS
                or (r.action == "skip" and r.dataset_key not in ready)
            )
        ]
        # An entry that failed in this request supplies no dataset, not even
        # the one an earlier publish left under its key, by key or by id.
        failed = [r for r in dataset_results if r.action == "error"]
        not_ready = {r.dataset_key for r in failed}
        pending: dict[str | uuid.UUID, PendingManifestDataset] = {}
        unsettled = await datasets_with_jobs_in_flight(
            db,
            [
                *(layer.dataset_id for layer in layers if layer.dataset_id),
                *ready.values(),
            ],
        )
        unsettled |= {ready[r.dataset_key] for r in failed if r.dataset_key in ready}
        bindings: dict[str, uuid.UUID] = {}
        for r in changing:
            if request.dry_run:
                planned = planned_publication(entries[r.dataset_key], r)
                pending[r.dataset_key] = planned
                if r.dataset_id is not None:
                    pending[r.dataset_id] = planned
                    # The dataset a key whose job is in flight already names,
                    # so its columns are checked as they are by id.
                    bindings.setdefault(r.dataset_key, r.dataset_id)
            else:
                not_ready.add(r.dataset_key)
                if r.dataset_id is not None:
                    unsettled.add(r.dataset_id)
        # Resolved before any map is written: a share link the apply mints
        # can be read only from its result, never again. Without it, a map
        # that would mint one publishes without it.
        app_url = None if request.dry_run else await _share_base_url(db, http_request)
        with withholding_share_links(db, not request.dry_run and app_url is None):
            results = await get_processing_port().apply_manifest_maps(
                db,
                maps,
                user,
                dry_run=request.dry_run,
                dataset_ids_by_key={
                    **{
                        key: id_
                        for key, id_ in bindings.items()
                        if key not in not_ready
                    },
                    **{
                        key: dataset_id
                        for key, dataset_id in ready.items()
                        if key not in not_ready
                    },
                },
                pending_datasets=pending,
                unsettled_dataset_ids=frozenset(unsettled),
                public_fallback=request.public_fallback,
                client=request.client,
                ip_address=_ip_address(http_request),
            )
        answered = [_map_result(result, app_url) for result in results]
        _name_failed_datasets(maps, answered, {r.dataset_key for r in failed})
        return answered
    except Exception:  # broad: the dataset results above must still reach the caller
        log.exception("manifest_maps_check_failed")
        return [_failed(entry.key, MAPS_CHECK_FAILED) for entry in maps]
    finally:
        await db.rollback()
