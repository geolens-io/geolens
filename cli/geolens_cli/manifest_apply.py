# SPDX-License-Identifier: Apache-2.0
"""Networked manifest apply helpers for `geolens apply`."""

from __future__ import annotations

import copy
import json
import math
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

import typer
from rich.console import Console
from rich.table import Table
from rich.text import Text

from ._sdk_helpers import (
    EXIT_AUTH,
    EXIT_BLOCKED,
    EXIT_GENERIC,
    EXIT_NETWORK,
    EXIT_SERVER,
    EXIT_USAGE,
    EXTENDED_REQUEST_TIMEOUT_SECONDS,
    UnreadableReply,
    call_sdk,
    long_request_timeout,
    may_have_started_work,
)
from .output import escape_controls

APPLY_ENDPOINT = "/ingest/manifest/apply"
_COUNT_KEYS = ("create", "update", "skip", "blocked", "error")
_MAP_COUNT_KEYS = ("create", "update", "skip", "error")

# The fixed 600s long-request bound (EXTENDED_REQUEST_TIMEOUT_SECONDS) can
# expire during an apply that is still succeeding. ManifestApplyRequest allows
# up to 100 datasets (backend/app/processing/ingest/manifest_schemas.py) and
# apply_manifest() resolves them sequentially (manifest_service.py). Each
# entry's dominant synchronous cost is its HTTP source download
# (`_download_http_source()` uses `make_safe_client(timeout=60.0)`); the entry
# is then written to the DB and its ingest job queued, with the GDAL/ogrinfo
# conversion left to the background worker. A manifest of many slow sources can
# therefore take well past 600s while every entry succeeds, so the bound scales
# with the entry count.
#
# That 60s is httpx's inactivity (read) timeout between chunks, not a total
# download deadline: a large source served slowly but steadily can run far
# longer. The formula below is a heuristic lower bound, not a guarantee;
# `--timeout`/`GEOLENS_MANIFEST_APPLY_TIMEOUT` (see `resolve_apply_timeout` and
# the `apply` command in main.py) override it, and `--timeout 0` removes the
# client-side timeout.

#: The backend's per-source HTTP download inactivity (read) timeout (see the
#: comment above): the dominant synchronous cost per manifest entry, and only a
#: heuristic lower bound. Not OGRINFO_TIMEOUT_SECONDS (300s), which bounds the
#: ingest/reupload preview probe already covered by
#: `_sdk_helpers.LONG_RUNNING_SDK_FUNCTIONS`; manifest apply never runs ogrinfo
#: inline.
MANIFEST_SOURCE_DOWNLOAD_TIMEOUT_SECONDS: float = 60.0

#: A per-entry buffer for the classification/authorization queries, quota
#: checks and DB insert+commit around the download. No backend constant exists
#: for this overhead; it is a round, conservative estimate.
MANIFEST_ENTRY_PROCESSING_MARGIN_SECONDS: float = 10.0

#: The base budget for a small manifest; reuses the fixed long-request bound so
#: few or fast entries are unaffected by the per-entry scaling.
MANIFEST_APPLY_BASE_TIMEOUT_SECONDS: float = EXTENDED_REQUEST_TIMEOUT_SECONDS

#: The post-timeout dry-run status check (``attempt_apply_timeout_status_check``)
#: does not need the entry-scaled budget: ``dry_run`` short-circuits before any
#: download/queue work (see ``MANIFEST_SOURCE_DOWNLOAD_TIMEOUT_SECONDS``), so
#: its cost does not grow with entry count. A short fixed bound keeps a stuck
#: server from making the check hang as long as a maximum-sized apply could
#: legitimately need (up to 7600s for 100 entries).
MANIFEST_APPLY_STATUS_CHECK_TIMEOUT_SECONDS: float = 30.0


def compute_manifest_apply_timeout(entry_count: int) -> float:
    """Batch-aware timeout budget, in seconds, for an apply POST sending
    ``entry_count`` dataset entries: a heuristic lower bound, not a guarantee
    the apply finishes within it.

    ``budget = MANIFEST_APPLY_BASE_TIMEOUT_SECONDS + entry_count *
    (MANIFEST_SOURCE_DOWNLOAD_TIMEOUT_SECONDS +
    MANIFEST_ENTRY_PROCESSING_MARGIN_SECONDS)``; see the comment above the
    constants for the rationale and the backend facts it mirrors.

    ``entry_count`` should be ``len(payload["datasets"])`` for the manifest
    being sent. It is linear with no separate ceiling: the backend's cap of 100
    datasets already bounds the worst case at
    ``MANIFEST_APPLY_BASE_TIMEOUT_SECONDS + 100 * 70 == 7600.0``, and a smaller
    ceiling would let a valid maximum-sized manifest of slow sources time out
    with earlier entries already queued. Nothing downstream re-clamps the
    value: ``long_request_timeout()`` assigns it straight to the httpx client.

    ``MANIFEST_SOURCE_DOWNLOAD_TIMEOUT_SECONDS`` (60s) is a per-chunk
    inactivity timeout, so a large source served slowly but steadily can take
    far longer than 70s per entry without failing. The formula is therefore a
    default for the common case; ``resolve_apply_timeout`` (the ``apply``
    command's ``--timeout``/``GEOLENS_MANIFEST_APPLY_TIMEOUT``) overrides it.

    A count above 100 still computes linearly; the backend rejects it on its own
    schema validation. A maps-only request gets the same budget as one dataset.
    """
    entry_count = max(1, entry_count)
    per_entry = (
        MANIFEST_SOURCE_DOWNLOAD_TIMEOUT_SECONDS
        + MANIFEST_ENTRY_PROCESSING_MARGIN_SECONDS
    )
    return MANIFEST_APPLY_BASE_TIMEOUT_SECONDS + entry_count * per_entry


def _entry_count(payload: Mapping[str, Any]) -> int:
    """Count submitted datasets. A maps-only v2 request can omit datasets."""
    datasets = payload.get("datasets", [])
    if isinstance(datasets, Sequence) and not isinstance(datasets, (str, bytes)):
        return len(datasets)
    return 1


class ManifestApplyTimeoutValueError(ValueError):
    """Raised by ``resolve_apply_timeout`` for a negative
    ``--timeout``/``GEOLENS_MANIFEST_APPLY_TIMEOUT`` value. A distinct type so
    ``main.py`` can map exactly this to ``EXIT_USAGE`` without swallowing an
    unrelated ``ValueError`` from the same ``try`` block."""


def resolve_apply_timeout(raw: float | None) -> float | None | Any:
    """Translate an already-parsed ``--timeout``/
    ``GEOLENS_MANIFEST_APPLY_TIMEOUT`` value into ``post_manifest_apply()``'s
    ``timeout=`` kwarg shape.

    ``raw`` is whatever click resolved: its ``envvar=`` precedence already makes
    the flag win over the env var, and its float coercion rejects a non-numeric
    value from either source. This function only does the domain translation:

    - ``raw is None``: neither was given; returns ``_UNSET`` so
      ``post_manifest_apply`` falls back to ``compute_manifest_apply_timeout``.
    - ``raw == 0``: an explicit request for no client-side read timeout;
      returns ``None`` (forwarded to ``long_request_timeout()``, which keeps the
      connect phase bounded).
    - any other non-negative value: returned as-is, overriding the formula.
    - negative: raises ``ManifestApplyTimeoutValueError``; click's float
      coercion cannot express "non-negative only".
    """
    if raw is None:
        return _UNSET
    # click's float coercion parses "nan", "inf" and overflowing literals like
    # "1e309" (which rounds to inf). `raw < 0` lets nan through (every NaN
    # comparison is False), and inf would reach `long_request_timeout()` as a
    # silently unbounded timeout that bypassed the documented `--timeout 0`
    # path. Rejected like analysis.py's require_finite() and main.py's other
    # `--timeout` checks.
    if not math.isfinite(raw):
        raise ManifestApplyTimeoutValueError(
            f"--timeout must be 0 or a positive, finite number of seconds, got {raw!r}."
        )
    if raw < 0:
        raise ManifestApplyTimeoutValueError(
            f"--timeout must be 0 or a positive number of seconds, got {raw!r}."
        )
    if raw == 0:
        return None
    return raw

#: URI schemes the backend manifest-apply path fetches server-side. Anything
#: without one of these schemes is a LOCAL relative path that must already
#: exist under the server's upload_staging_dir — `apply` never transfers it.
_REMOTE_URI_SCHEMES = frozenset({"http", "https", "s3"})


def find_local_source_uris(document: Mapping[str, Any]) -> list[str]:
    """Return manifest source URIs that point at LOCAL (relative) paths.

    `geolens apply` only POSTs the manifest JSON — it never uploads
    the files those sources reference. The backend resolves a scheme-less
    ``uri`` against its own ``upload_staging_dir``, so a local path in the
    manifest is silently unresolved unless the operator pre-staged it. We
    surface these up front so the user is told to use ``geolens publish``
    instead of getting opaque backend skips/errors.

    A URI is treated as local when it has no recognized remote scheme
    (http/https/s3). Matches the backend classifier in
    ``app.processing.ingest.manifest_sources.classify_manifest_source``.
    """
    local: list[str] = []
    datasets = document.get("datasets")
    if not isinstance(datasets, Sequence):
        return local
    for dataset in datasets:
        if not isinstance(dataset, Mapping):
            continue
        sources = dataset.get("sources")
        if not isinstance(sources, Sequence):
            continue
        for source in sources:
            if not isinstance(source, Mapping):
                continue
            uri = source.get("uri")
            if not isinstance(uri, str) or not uri:
                continue
            if urlsplit(uri).scheme.lower() not in _REMOTE_URI_SCHEMES:
                local.append(uri)
    return local


class ManifestApplyRequestError(Exception):
    """Raised when the backend apply request fails before a response body applies.

    ``undecodable`` means a reply arrived whose body could not be decoded.
    """

    def __init__(
        self, message: str, *, exit_code: int, undecodable: bool = False
    ) -> None:
        super().__init__(message)
        self.message = message
        self.exit_code = exit_code
        self.undecodable = undecodable


class _Unset:
    """Sentinel distinguishing "no timeout override given" (compute the
    heuristic formula) from an explicit ``None`` (--timeout 0 -- no
    client-side read timeout at all). A
    bare ``None`` default cannot carry that distinction since ``None``
    IS one of the two meaningful values here."""

    def __repr__(self) -> str:  # pragma: no cover - debugging aid only
        return "<unset>"


_UNSET = _Unset()


class ManifestApplyTimeout(Exception):
    """Raised when the apply POST itself times out and no response body ever
    arrived, unlike ``ManifestApplyRequestError`` (a response arrived and was
    an error).

    Carries ``entry_count``/``budget`` so ``report_apply_timeout`` can build its
    message without recomputing them.

    ``budget`` is ``None`` when the operator asked for no client-side read
    timeout (``--timeout 0``) and a connect, write or pool timeout still fired.
    """

    def __init__(self, *, entry_count: int, budget: float | None) -> None:
        if budget is None:
            budget_text = "with no client-side read timeout (--timeout 0)"
        else:
            budget_text = f"after {budget:.0f}s"
        super().__init__(
            f"Manifest apply request timed out {budget_text} "
            f"({entry_count} dataset(s) submitted)."
        )
        self.entry_count = entry_count
        self.budget = budget
        # Same shape as ManifestApplyRequestError.exit_code, so main.py's
        # `apply` handles both uniformly.
        self.exit_code = EXIT_NETWORK


def build_apply_payload(
    document: Mapping[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    """Return the backend apply payload without mutating the loaded manifest."""

    payload = copy.deepcopy(dict(document))
    payload["dry_run"] = dry_run
    return payload


def _detail_from_response(response: Any) -> str | None:
    """The error detail GeoLens sent, or None for a reply that isn't one, whose
    text may be an unrelated page."""
    try:
        body = response.json()
    except ValueError:
        body = None

    if isinstance(body, Mapping):
        detail = body.get("detail") or body.get("message")
        if detail:
            if isinstance(detail, str):
                return detail
            return json.dumps(detail, sort_keys=True, default=str)
    return None


MAY_HAVE_APPLIED = (
    "The server may have applied some entries. Run `geolens apply --dry-run <path>` "
    "to check them before retrying."
)


def _unreadable_apply_reply(status_code: int | None, *, dry_run: bool) -> str:
    status = "" if status_code is None else f" ({status_code})"
    message = f"Manifest apply reply could not be read{status}."
    if dry_run or not may_have_started_work(status_code):
        return message
    return f"{message} {MAY_HAVE_APPLIED}"


def _exit_code_for_status(status_code: int) -> int:
    if status_code in {401, 403}:
        return EXIT_AUTH
    if status_code == 422:
        return EXIT_USAGE
    if 500 <= status_code <= 599:
        return EXIT_SERVER
    return EXIT_GENERIC


def post_manifest_apply(
    client: Any,
    payload: Mapping[str, Any],
    *,
    timeout: float | None | _Unset = _UNSET,
) -> dict[str, Any]:
    """POST a validated manifest through the SDK-owned HTTP client.

    The backend validates and applies the manifest (create/update/skip/error
    per dataset) before responding, which can outlast AppState.sdk()'s plain
    30s bound for a manifest with many datasets. Wrapped in
    ``long_request_timeout()``.

    The default timeout is batch-aware (``compute_manifest_apply_timeout``; see
    the comment above ``MANIFEST_SOURCE_DOWNLOAD_TIMEOUT_SECONDS``). A timeout
    raises ``ManifestApplyTimeout``, not a raw ``typer.Exit``, so the caller can
    report the batch size and that the server keeps applying
    (``report_apply_timeout``).

    ``timeout`` overrides the batch-aware budget. Three states, since the
    computed heuristic is only a lower bound and an operator must be able to ask
    for no timeout at all:

    - omitted (``_UNSET``): compute the batch-aware formula.
    - ``None``: no client-side read timeout (``--timeout 0``), forwarded to
      ``long_request_timeout()``, which keeps the connect phase bounded.
    - a ``float``: exactly that many seconds. The post-timeout dry-run status
      check uses a short fixed ``MANIFEST_APPLY_STATUS_CHECK_TIMEOUT_SECONDS``
      because dry_run does no download/queue work.
    """
    entry_count = _entry_count(payload)
    if timeout is _UNSET:
        budget: float | None = compute_manifest_apply_timeout(entry_count)
    else:
        budget = timeout
    dry_run = payload.get("dry_run") is True
    with long_request_timeout(client, timeout=budget) as httpx_client:
        try:
            response = call_sdk(
                httpx_client.post,
                url=APPLY_ENDPOINT,
                json=dict(payload),
                raise_unreadable=not dry_run,
                on_timeout=lambda: ManifestApplyTimeout(
                    entry_count=entry_count, budget=budget
                ),
            )
        except UnreadableReply:
            raise ManifestApplyRequestError(
                _unreadable_apply_reply(None, dry_run=dry_run),
                exit_code=EXIT_SERVER,
                undecodable=True,
            ) from None
    status_code = int(response.status_code)
    unreadable = _unreadable_apply_reply(status_code, dry_run=dry_run)
    if status_code != 200:
        detail = _detail_from_response(response)
        raise ManifestApplyRequestError(
            unreadable
            if detail is None
            else f"Manifest apply request failed ({status_code}): {detail}",
            exit_code=_exit_code_for_status(status_code),
        )

    try:
        parsed = response.json()
    except ValueError:
        parsed = None
    if not isinstance(parsed, Mapping):
        raise ManifestApplyRequestError(unreadable, exit_code=EXIT_SERVER)
    return dict(parsed)


def has_create_only_entries(document: Mapping[str, Any]) -> bool:
    """Whether a validated v2 manifest requests create-only publishing."""
    return document.get("manifest_version") == "2" and any(
        entry.get("create_only") is True
        for group in ("datasets", "maps")
        for entry in document.get(group) or []
    )


_CREATE_ONLY_CONFLICT = (
    "A050 tells you the key is occupied. Check whether it belongs to this "
    "attempt or another publish before choosing a new key."
)
_VERIFY_PUBLISH = (
    "Verify the jobs and published items in GeoLens. Use `geolens status --job <id>` "
    "to check a known job and find its dataset ID when available."
)
_MAP_ONLY_RETRY = (
    "Resolve any dataset errors and confirm which maps this attempt published. "
    "If any maps still need publishing, wait for their datasets to be ready, "
    "then apply a v2 manifest with `datasets: []` and only those maps. "
    "Use the verified `dataset_id` in place of `dataset_key` for each layer "
    "and keep each map's `create_only` setting."
)


def build_apply_timeout_message(
    exc: ManifestApplyTimeout, payload: Mapping[str, Any] | None = None
) -> str:
    """Human-readable explanation for a batch-aware apply timeout."""
    budget_phrase = (
        "with no client-side timeout"
        if exc.budget is None
        else f"after {exc.budget:.0f}s"
    )
    prefix = (
        f"Manifest apply timed out {budget_phrase} "
        f"({exc.entry_count} dataset(s) submitted)."
    )
    if payload is not None and has_create_only_entries(payload):
        if payload.get("dry_run") is True:
            return f"{prefix} Retry the preview with a larger --timeout."
        guidance = (
            f"{prefix} The server may still be applying entries. "
            f"{_CREATE_ONLY_CONFLICT} A dry run shows what would happen now."
        )
        if payload.get("datasets"):
            guidance += f" {_VERIFY_PUBLISH}"
        if payload.get("maps"):
            guidance += f" {_MAP_ONLY_RETRY}"
        return guidance
    return (
        f"{prefix} The server does "
        "NOT stop applying when this request does -- it keeps "
        "processing the manifest sequentially. Every entry it has "
        "reached is recorded before its source is downloaded, so "
        "re-running this exact command attaches to an entry still "
        "being staged and skips one already queued or completed. Run "
        "`geolens apply --dry-run <path>` to see which entries the "
        "server has already settled. Or re-run with `--timeout 0` to "
        "wait for the server, or a larger value, if the manifest's own "
        "sources are just legitimately slow."
    )


def attempt_apply_timeout_status_check(
    client: Any, payload: Mapping[str, Any]
) -> dict[str, Any] | None:
    """Preview how the server would classify each entry after an apply timeout.

    The dry run never downloads or queues anything. A create-only entry can
    report A050 for a key reserved by this attempt or another publish. The
    follow-up is bounded by ``MANIFEST_APPLY_STATUS_CHECK_TIMEOUT_SECONDS`` and
    returns ``None`` if it fails.

    Side-effect-free (no ``output`` printing) so a ``--json`` caller can build
    one structured payload; ``report_apply_timeout`` is the human-mode wrapper.

    Catches every failure shape, including the ``typer.Exit`` that ``call_sdk``
    raises for a plain network error: a failure here must degrade to "status
    unavailable" rather than crash a command already reporting an error.
    """
    status_payload = dict(payload)
    status_payload["dry_run"] = True
    try:
        status = post_manifest_apply(
            client,
            status_payload,
            timeout=MANIFEST_APPLY_STATUS_CHECK_TIMEOUT_SECONDS,
        )
        return with_create_only_guidance(status, payload)
    except (ManifestApplyTimeout, ManifestApplyRequestError, typer.Exit, Exception):
        return None


def report_apply_timeout(
    client: Any,
    payload: Mapping[str, Any],
    exc: ManifestApplyTimeout,
    output: Any,
) -> dict[str, Any] | None:
    """Human-mode wrapper: prints the timeout explanation, attempts the dry-run
    status follow-up (``attempt_apply_timeout_status_check``) and warns if it
    could not be completed. Returns the status report (or ``None``).

    Not for ``--json``, whose single structured payload would be duplicated by
    ``output.error()``/``output.warn()``; main.py's json branch calls
    ``attempt_apply_timeout_status_check`` directly.
    """
    output.error(build_apply_timeout_message(exc, payload))
    status = attempt_apply_timeout_status_check(client, payload)
    if status is None:
        warning = (
            "Could not retrieve a completion status for this manifest "
            "right now (the status check itself failed or timed out "
            f"after {MANIFEST_APPLY_STATUS_CHECK_TIMEOUT_SECONDS:.0f}s)."
        )
        if not has_create_only_entries(payload):
            warning += (
                " Re-running the same command is still the way forward: the "
                "server records each entry before downloading its source, "
                "so a re-apply attaches to one still being staged rather "
                "than queueing it again."
            )
        output.warn(warning)
    return status


def summarize_results(response: Mapping[str, Any]) -> dict[str, int]:
    """Count apply result actions in deterministic key order."""

    counts = dict.fromkeys(_COUNT_KEYS, 0)
    results = response.get("results")
    if not isinstance(results, list):
        return counts

    for result in results:
        if not isinstance(result, Mapping):
            continue
        action = result.get("action")
        if action in counts:
            counts[str(action)] += 1
    return counts


def _map_results(response: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The version 2 `maps` results; empty for a version 1 response."""
    maps = response.get("maps")
    if not isinstance(maps, list):
        return []
    return [item for item in maps if isinstance(item, Mapping)]


def summarize_map_results(response: Mapping[str, Any]) -> dict[str, int]:
    """Count map result actions in deterministic key order."""

    counts = dict.fromkeys(_MAP_COUNT_KEYS, 0)
    for item in _map_results(response):
        action = item.get("action")
        if action in counts:
            counts[str(action)] += 1
    return counts


def apply_report_payload(path: Path, response: Mapping[str, Any]) -> dict[str, Any]:
    """Return deterministic JSON output for `geolens --json apply`."""

    report = _dataset_report_payload(path, response)
    if isinstance(response.get("maps"), list):
        report["map_counts"] = summarize_map_results(response)
        report["maps"] = response["maps"]
    return report


def _dataset_report_payload(
    path: Path, response: Mapping[str, Any]
) -> dict[str, Any]:
    return {
        "accepted": bool(response.get("accepted")),
        "counts": summarize_results(response),
        "dry_run": bool(response.get("dry_run")),
        "ok": bool(response.get("accepted"))
        and not has_apply_errors(response)
        and not has_blocked_results(response),
        "path": str(path),
        "results": response.get("results", []),
    }


_DEFERRED_MAP_CODE = "A052"
_LOWERED_MAP_CODE = "A077"


def with_create_only_guidance(
    response: dict[str, Any], document: Mapping[str, Any]
) -> dict[str, Any]:
    """Give protected publishes retry advice in the existing result messages."""
    if not has_create_only_entries(document):
        return response
    guided = copy.deepcopy(response)
    for entries, results, result_key in (
        ("datasets", "results", "dataset_key"),
        ("maps", "maps", "map_key"),
    ):
        protected = {
            entry["key"]
            for entry in document.get(entries) or []
            if entry.get("create_only") is True
        }
        items = guided.get(results)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get("messages"), list):
                continue
            key = item.get(result_key)
            for message in item["messages"]:
                if not isinstance(message, dict):
                    continue
                if (
                    message.get("code") == "A050"
                    and isinstance(key, str)
                    and key in protected
                ):
                    message["fix"] = _CREATE_ONLY_CONFLICT
                if (
                    results == "maps"
                    and document.get("dry_run") is not True
                    and message.get("code") == _DEFERRED_MAP_CODE
                    and message.get("severity") == "error"
                ):
                    message["fix"] = (
                        f"{_VERIFY_PUBLISH} {_MAP_ONLY_RETRY} "
                        "Use --wait on the first apply of new datasets and their "
                        "maps to retry deferred maps after all dataset entries succeed."
                    )
    return guided


def deferred_map_keys(response: Mapping[str, Any]) -> list[str]:
    """Keys of maps the server held back until their datasets finish (A052)."""

    return [
        str(item["map_key"])
        for item in _map_results(response)
        if item.get("map_key")
        and any(
            isinstance(message, Mapping) and message.get("code") == _DEFERRED_MAP_CODE
            for message in item.get("messages") or []
        )
    ]


def _entry_succeeded(result: Mapping[str, Any]) -> bool:
    """A dataset entry that finished: followed to complete, or an unchanged skip."""
    status = result.get("final_status")
    if status is not None:
        return status == "complete"
    return result.get("action") == "skip"


def _created_dataset_id(key: str, results: Sequence[Mapping[str, Any]]) -> str | None:
    matches = [result for result in results if result.get("dataset_key") == key]
    if len(matches) != 1:
        return None
    result = matches[0]
    dataset_id = result.get("dataset_id")
    if (
        result.get("action") != "create"
        or result.get("final_status") != "complete"
        or not result.get("job_id")
        or not isinstance(dataset_id, str)
    ):
        return None
    try:
        parsed = UUID(dataset_id)
    except ValueError:
        return None
    return dataset_id if str(parsed) == dataset_id.lower() else None


def _maps_for_retry(
    document: Mapping[str, Any], keys: set[str], results: Sequence[Mapping[str, Any]]
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    deferred = [
        item
        for item in document.get("maps") or []
        if isinstance(item, Mapping) and item.get("key") in keys
    ]
    if not all(_entry_succeeded(result) for result in results):
        reason = (
            "a dataset entry in this run did not succeed"
            if has_create_only_entries(document)
            else "a dataset in this run did not finish; run apply again once it does"
        )
        return [], {item["key"]: reason for item in deferred}

    # A key can be reused while another job finishes. Bind every protected
    # layer to the dataset this publish created, or hold back its whole map.
    created = {
        entry["key"]: _created_dataset_id(entry["key"], results)
        for entry in document.get("datasets") or []
        if entry.get("create_only") is True
    }
    ready = []
    reasons = {}
    for item in deferred:
        retry = copy.deepcopy(dict(item))
        for layer in retry["layers"]:
            key = layer.get("dataset_key")
            if key not in created:
                continue
            if created[key] is None:
                reasons[item["key"]] = f"could not confirm the dataset ID for {key}"
                break
            del layer["dataset_key"]
            layer["dataset_id"] = created[key]
        else:
            ready.append(retry)
    return ready, reasons


def _valid_retry_map(item: Mapping[str, Any]) -> bool:
    if item.get("action") not in _MAP_COUNT_KEYS:
        return False
    for field, kind in (
        ("groups", str),
        ("messages", Mapping),
        ("removed_layers", Mapping),
    ):
        values = item.get(field, [])
        if not isinstance(values, list) or not all(isinstance(v, kind) for v in values):
            return False
    links = item.get("links")
    return links is None or (
        isinstance(links, Mapping)
        and all(value is None or isinstance(value, str) for value in links.values())
    )


def _recover_retry_links(item: Mapping[str, Any]) -> dict[str, str]:
    """A malformed result may still contain a share link we can't fetch again."""
    links = item.get("links")
    if not isinstance(links, Mapping):
        return {}
    return {
        name: links[name]
        for name in ("viewer", "share", "embed")
        if isinstance(links.get(name), str) and links[name]
    }


def _retry_map_results(
    response: Mapping[str, Any], requested: set[str]
) -> tuple[dict[str, Mapping[str, Any]], dict[str, str]]:
    results: dict[str, Mapping[str, Any]] = {}
    reasons = dict.fromkeys(requested, "retry failed: missing or invalid map result")
    for item in _map_results(response):
        key = item.get("map_key")
        if not isinstance(key, str) or key not in requested:
            continue
        if key in results:
            reasons[key] = "retry failed: duplicate map result"
            if "share" in _recover_retry_links(results[key]):
                continue
        elif _valid_retry_map(item):
            del reasons[key]
        results[key] = item
    accepted = response.get("accepted")
    # The server sets accepted=false when every requested map failed.
    confirmed = accepted is True or (
        accepted is False
        and not reasons
        and all(item["action"] == "error" for item in results.values())
    )
    if not confirmed or response.get("dry_run") is not False:
        reasons = dict.fromkeys(
            requested, "retry failed: the server did not confirm a live apply"
        )
    return results, reasons


def retry_deferred_maps(
    client: Any,
    document: Mapping[str, Any],
    response: Mapping[str, Any],
    *,
    timeout: float | None | _Unset = _UNSET,
) -> tuple[dict[str, Any], int]:
    """Send the maps the server deferred (A052) again, once their datasets finish.

    The maps are sent only when every dataset entry in this run completed;
    otherwise each keeps its A052 result with a ``not_retried`` reason. The request has the
    document's request-level fields, no datasets and only those maps, so nothing
    is uploaded or queued again. A map that names a create-only dataset from
    this run waits unless its job confirmed the dataset ID.
    Returns the merged response and an exit code.
    A failed request or malformed result sets a nonzero exit code. Affected maps
    retain their A052 result with a ``not_retried`` reason and any recovered links.
    """
    merged = dict(response)
    results = [r for r in response.get("results") or [] if isinstance(r, Mapping)]
    keys = set(deferred_map_keys(response))
    to_send, reasons = _maps_for_retry(document, keys, results)
    final: dict[str, Mapping[str, Any]] = {}
    failure = 0
    if to_send:
        request: dict[str, Any] = {
            name: copy.deepcopy(document[name])
            for name in ("manifest_version", "client", "catalog", "public_fallback")
            if name in document
        }
        request.update(datasets=[], maps=to_send, dry_run=False)
        try:
            again = post_manifest_apply(client, request, timeout=timeout)
            final, errors = _retry_map_results(again, {m["key"] for m in to_send})
            if errors:
                reasons.update(errors)
                failure = EXIT_SERVER
        except (ManifestApplyRequestError, ManifestApplyTimeout, typer.Exit) as exc:
            failure = int(exc.exit_code or EXIT_GENERIC)
            # Server error text can echo a link from the accepted report.
            for item in to_send:
                reasons[item["key"]] = "retry failed: the request did not complete"
    merged["maps"] = [
        _with_retry_outcome(m, final, reasons) for m in response.get("maps") or []
    ]
    return merged, failure


def _with_lowered_sharing(
    first: Mapping[str, Any], final: Mapping[str, Any]
) -> dict[str, Any]:
    """``final`` with what the first answer said of sharing it had already
    lowered (A077), such as ended share links. The retry can't know of it."""
    kept = [
        message if final["action"] == "error" else {**message, "fix": None}
        for message in first.get("messages") or []
        if isinstance(message, Mapping) and message.get("code") == _LOWERED_MAP_CODE
    ]
    return {**final, "messages": [*(final.get("messages") or []), *kept]}


def _with_retry_outcome(
    item: Any, final: Mapping[str, Any], reasons: Mapping[str, str]
) -> Any:
    if not isinstance(item, Mapping):
        return item
    key = str(item.get("map_key"))
    if key not in reasons:
        return _with_lowered_sharing(item, final[key]) if key in final else item

    fallback = {**item, "not_retried": reasons[key]}
    if recovered := _recover_retry_links(final.get(key, {})):
        fallback["links"] = recovered
    return fallback


class ApplyWaitFailed(Exception):
    """The wait ended because a job's status could not be read.

    ``response`` is the accepted response with what the wait learned.
    """

    def __init__(self, response: dict[str, Any], exit_code: int) -> None:
        super().__init__("A queued job's status could not be read")
        self.response = response
        self.exit_code = exit_code


def wait_for_apply_jobs(
    client: Any,
    response: Mapping[str, Any],
    *,
    instance: str,
    credential_kind: str,
    credential_provenance: str | None,
    on_client_replaced: Callable[[Any], None] | None = None,
) -> dict[str, Any]:
    """Follow every queued job to its end and stamp each result with the outcome.

    A skip that names a job is an identical manifest already queued or finished,
    so its job is followed too. An update runs under a refresh run, found through
    the job that queued it. A job with no run (a first import) is followed through the job itself.
    ``final_status`` is one of complete, failed, blocked or cancelled.

    ``ApplyWaitFailed`` when a job's status can't be read, with the outcomes and
    run ids known by then.
    """
    from . import refresh as _refresh

    active_client = client

    def replace_client(replacement: Any) -> None:
        nonlocal active_client
        active_client = replacement
        if on_client_replaced is not None:
            on_client_replaced(replacement)

    waited = copy.deepcopy(dict(response))
    results = waited.get("results")
    if not isinstance(results, list):
        return waited
    for result in results:
        if not (
            isinstance(result, dict)
            and result.get("action") in {"create", "update", "skip"}
            and result.get("job_id")
        ):
            continue
        job_id = UUID(str(result["job_id"]))

        def follow_run(job_id=job_id, result=result):
            if not result.get("dataset_id"):
                return None
            try:
                return _refresh.wait_for_refresh_run(
                    active_client,
                    UUID(str(result["dataset_id"])),
                    None,
                    ingest_job_id=job_id,
                    instance=instance,
                    credential_kind=credential_kind,
                    credential_provenance=credential_provenance,
                    on_reauthenticated=replace_client,
                )
            except _refresh.RefreshRequestError:
                return None

        def stamp(poll, result=result):
            if poll.run_id is not None:
                result["run_id"] = poll.run_id
            if poll.exit_code is not None:
                raise ApplyWaitFailed(waited, poll.exit_code)
            result["final_status"] = "complete" if poll.succeeded else poll.status
            result["run_id"] = poll.run_id
            if poll.dataset_id and not result.get("dataset_id"):
                result["dataset_id"] = poll.dataset_id
            if poll.error_message:
                result["error_message"] = poll.error_message
            if result.get("message"):
                result["message"] = _message_cell(result)
            if poll.status == "blocked":
                result["review_reasons"] = _refresh.blocked_review_reasons(poll)

        poll = follow_run()
        if poll is None:
            poll = _refresh.wait_for_refresh(
                active_client,
                job_id,
                instance=instance,
                credential_kind=credential_kind,
                credential_provenance=credential_provenance,
                on_reauthenticated=replace_client,
            )
            if poll.exit_code is None:
                # The job can end before its run exists (a retry racing the
                # original request); a review hold shows only on the run, so
                # look again. A job that failed stays failed if that read does.
                late = follow_run()
                if late is not None and late.exit_code is not None and not poll.succeeded:
                    stamp(poll)
                poll = late or poll
        stamp(poll)
        # Only a job that replaced existing data has a run.
        if poll.succeeded and poll.run_id is not None:
            paused = _refresh.read_retention_paused(active_client, job_id)
            if paused is not None:
                result["retention_paused"] = paused
    return waited


def apply_exit_code(response: Mapping[str, Any]) -> int:
    """1 if anything errored or failed, else 6 if anything is blocked, else 0."""
    if has_apply_errors(response):
        return EXIT_GENERIC
    return EXIT_BLOCKED if has_blocked_results(response) else 0


def is_blocked(result: Any) -> bool:
    """True for an entry held for review: reported blocked, or followed to a hold."""
    return isinstance(result, Mapping) and "blocked" in (
        result.get("action"),
        result.get("final_status"),
    )


def has_blocked_results(response: Mapping[str, Any]) -> bool:
    """True when any entry is held for review."""
    results = response.get("results")
    return isinstance(results, list) and any(is_blocked(result) for result in results)


def has_apply_errors(response: Mapping[str, Any]) -> bool:
    """Return True when the backend rejected or any result is an error."""

    if response.get("accepted") is False:
        return True
    if any(item.get("action") == "error" for item in _map_results(response)):
        return True
    results = response.get("results")
    if not isinstance(results, list):
        return False
    return any(
        isinstance(result, Mapping)
        and (
            result.get("action") == "error"
            or result.get("final_status") in {"failed", "cancelled", "timed_out"}
        )
        for result in results
    )


def _cell(result: Mapping[str, Any], key: str) -> str:
    value = result.get(key)
    if value is None:
        return "-"
    if isinstance(value, list):
        return "; ".join(str(item) for item in value) or "-"
    return str(value)


def _message_cell(result: Mapping[str, Any]) -> str:
    """The server's message, or how the wait ended where that says queued."""
    final = result.get("final_status")
    if final in {"failed", "cancelled"} and result.get("error_message"):
        return _cell(result, "error_message")
    if final == "complete" and result.get("action") == "create":
        return "Dataset imported."
    if final == "complete" and result.get("action") == "update":
        return "Dataset is up to date."
    return _cell(result, "message")


def render_apply_summary(
    console: Console,
    path: Path,
    response: Mapping[str, Any],
) -> None:
    """Render a human-readable apply result table."""

    counts = summarize_results(response)
    mode = "Dry run" if response.get("dry_run") else "Apply"
    console.print(
        (
            f"{mode}: {path} "
            f"(create={counts['create']}, update={counts['update']}, "
            f"skip={counts['skip']}, blocked={counts['blocked']}, "
            f"error={counts['error']})"
        ),
        soft_wrap=True,
        markup=False,
    )

    table = Table(title="Manifest apply results")
    table.add_column("DATASET", overflow="fold")
    table.add_column("ACTION")
    table.add_column("DATASET ID", overflow="fold")
    table.add_column("JOB ID", overflow="fold")
    results = response.get("results", [])
    waited = isinstance(results, list) and any(
        isinstance(result, Mapping) and "final_status" in result for result in results
    )
    if waited:
        table.add_column("STATUS")
    with_run = isinstance(results, list) and any(
        isinstance(result, Mapping) and result.get("run_id") for result in results
    )
    if with_run:
        table.add_column("RUN ID", overflow="fold")
    table.add_column("MESSAGE", overflow="fold")

    if isinstance(results, list):
        for result in results:
            if not isinstance(result, Mapping):
                continue
            table.add_row(
                *(
                    Text(escape_controls(cell))
                    for cell in (
                        _cell(result, "dataset_key"),
                        _cell(result, "action"),
                        _cell(result, "dataset_id"),
                        _cell(result, "job_id"),
                        *((_cell(result, "final_status"),) if waited else ()),
                        *((_cell(result, "run_id"),) if with_run else ()),
                        _message_cell(result),
                    )
                )
            )

    console.print(table)
    _render_dataset_details(console, results)
    _render_map_results(console, response)


def _print_line(console: Console, line: str) -> None:
    console.print(line, soft_wrap=True, markup=False, highlight=False)


def _message_lines(messages: Any, indent: str) -> list[str]:
    if not isinstance(messages, list):
        return []
    lines = []
    for message in messages:
        if not isinstance(message, Mapping):
            continue
        layer = f" (layer {message['layer']})" if message.get("layer") else ""
        lines.append(
            f"{indent}{message.get('severity', 'info')} {message.get('code', '')}"
            f"{layer}: {message.get('message', '')}"
        )
        if message.get("fix"):
            lines.append(f"{indent}  Fix: {message['fix']}")
    return lines


def _link_lines(links: Any, indent: str) -> list[str]:
    if not isinstance(links, Mapping):
        return []
    return [f"{indent}{name}: {url}" for name, url in links.items() if url]


def _render_dataset_details(console: Console, results: Any) -> None:
    """Visibility, links and coded messages that version 2 adds to each entry,
    and a retention rule its import paused."""
    from . import refresh as _refresh

    if not isinstance(results, list):
        return
    for result in results:
        if not isinstance(result, Mapping):
            continue
        lines = []
        if result.get("visibility"):
            lines.append(f"  visibility: {result['visibility']}")
        lines += _link_lines(result.get("links"), "  ")
        lines += _message_lines(result.get("messages"), "  ")
        if result.get("retention_paused"):
            text = _refresh.retention_paused_text(result["retention_paused"])
            lines.append(f"  warning: {text}")
        if lines:
            _print_line(console, f"{result.get('dataset_key')}:")
            for line in lines:
                _print_line(console, line)


def _render_map_results(console: Console, response: Mapping[str, Any]) -> None:
    maps = _map_results(response)
    if not maps:
        return
    counts = summarize_map_results(response)
    _print_line(
        console,
        "Maps: "
        + ", ".join(f"{key}={counts[key]}" for key in _MAP_COUNT_KEYS),
    )
    table = Table(title="Manifest map results")
    for column in ("MAP", "ACTION", "MAP ID", "VISIBILITY", "STYLING"):
        table.add_column(column, overflow="fold")
    for item in maps:
        table.add_row(
            *(
                Text(escape_controls(_cell(item, key)))
                for key in ("map_key", "action", "map_id", "visibility", "styling")
            )
        )
    console.print(table)
    for item in maps:
        lines = _link_lines(item.get("links"), "  ")
        if item.get("groups"):
            lines.append("  groups: " + ", ".join(str(g) for g in item["groups"]))
        for layer in item.get("removed_layers") or []:
            if isinstance(layer, Mapping):
                where = f" ({layer['link']})" if layer.get("link") else ""
                lines.append(f"  removed layer {layer.get('key')}{where}")
        lines += _message_lines(item.get("messages"), "  ")
        if item.get("not_retried"):
            lines.append(f"  not retried: {item['not_retried']}")
        if lines:
            _print_line(console, f"{item.get('map_key')}:")
            for line in lines:
                _print_line(console, line)
