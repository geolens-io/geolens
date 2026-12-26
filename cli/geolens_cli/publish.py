# SPDX-License-Identifier: Apache-2.0
"""3-step ingest flow — upload → preview → commit.

Hand-maintained — NOT regenerated. Implements the upload workaround for
the broken generated ``BodyUploadFileIngestUploadPost.to_multipart()`` by
calling httpx through the SDK-owned client. There is no direct
``import httpx`` here: ``client.get_httpx_client()`` is the SDK's public
surface for advanced use, and the dep list (`cli/pyproject.toml`) declares no
httpx direct dependency (only transitive via the geolens SDK).

Commit is NOT idempotent. On a duplicate-commit response we print a clear
"already committed" message and exit cleanly; we do NOT auto-retry. The
backend currently returns 400 for this case, but the SDK parses both 400 and
409 as ``ProblemDetail`` so the CLI handles both defensively by matching on
the detail text.

``CommitResponse`` only carries ``{job_id, message, status}``, so the
dataset URL is constructed via a follow-up ``GET /jobs/{job_id}`` poll
that resolves ``job_id`` to ``dataset_id``. With ``--no-wait``, the URL
is None while the dataset doesn't exist.

``CommitRequest`` has no ``tags`` field, so ``--tags`` and ``--collection`` are
applied AFTER the commit resolves a dataset id (see
``apply_publish_extras``): tags become record keywords, and the
collection is resolved by id or exact name. Both need ``--wait``.
"""

from __future__ import annotations

import mimetypes
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

import typer

from ._sdk_helpers import (
    EXIT_GENERIC,
    EXIT_NETWORK,
    EXIT_SERVER,
    PollDeadlineExceeded,
    UnreadableReply,
    call_sdk,
    long_request_timeout,
    poll_until,
)
from .refresh import describe_failure_reason

#: Upload returns 201 Created (UploadResponse).
UPLOAD_OK_STATUS = 201

#: Preview returns 200 OK (PreviewResponse | RasterPreviewResponse).
PREVIEW_OK_STATUS = 200

#: Commit returns 202 Accepted (CommitResponse with status="pending").
COMMIT_OK_STATUS = 202

#: GET /jobs/{job_id} returns 200 OK (JobStatusResponse with optional
#: dataset_id).
JOB_STATUS_OK_STATUS = 200

#: The backend emits 400 for duplicate commits; the SDK documents 409 too, so
#: either is accepted.
COMMIT_DUPLICATE_STATUSES: tuple[int, ...] = (400, 409)

#: Detail-text marker the backend uses for the duplicate-commit path:
#: "Job already processed" (backend/app/processing/ingest/router.py).
_DUPLICATE_DETAIL_NEEDLE = "already processed"

_DEFAULT_POLL_INTERVAL_SECONDS: float = 1.0
_DEFAULT_POLL_TIMEOUT_SECONDS: float = 120.0

#: Bound for the one-shot follow-up read a caller makes after a "timeout" or
#: "poll_failed" PollOutcome, to catch a dataset_id that resolved a moment too
#: late or a status that has since gone terminal. The SDK transport defaults to
#: no timeout, so without this a stalled connection would hang the command
#: instead of reporting the outcome it already has.
_SNAPSHOT_REQUEST_TIMEOUT_SECONDS: float = 5.0

#: Job statuses that mean the job will never produce a dataset_id, so --wait
#: stops polling. "failed" and "cancelled" match refresh.wait_for_refresh;
#: "fanned_out" is added because the parent of a multi-layer commit is marked
#: fanned_out and never gets its own dataset_id (commit_fan_out in
#: backend/app/processing/ingest/router.py).
_TERMINAL_NO_DATASET_STATUSES = frozenset({"failed", "cancelled", "fanned_out"})

# Informational; the backend re-validates content via puremagic, so a spoofed
# content type is harmless here.
_MIME_BY_EXT: dict[str, str] = {
    ".geojson": "application/geo+json",
    ".json": "application/json",
    ".gpkg": "application/geopackage+sqlite3",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
    ".csv": "text/csv",
    ".zip": "application/zip",
    # KML/KMZ are IANA-registered; FlatGeobuf has no registered type, so the
    # vendor tree name the FlatGeobuf project uses stands in.
    ".kml": "application/vnd.google-earth.kml+xml",
    ".kmz": "application/vnd.google-earth.kmz",
    ".fgb": "application/vnd.flatgeobuf",
}


def guess_mime(path: Path) -> str:
    """Return the MIME for a spatial file. Backend re-validates content."""
    by_ext = _MIME_BY_EXT.get(path.suffix.lower())
    if by_ext:
        return by_ext
    guessed, _ = mimetypes.guess_type(path.name)
    return guessed or "application/octet-stream"


def upload_file(
    client: Any, path: Path, *, manifest_dataset_key: str | None = None
) -> Any:
    """Upload a file via the SDK-owned httpx client.

    The multipart payload is built directly on the client so the file streams
    from disk under ``long_request_timeout`` instead of being wrapped in the
    generated body model. A local raster manifest source can supply its key
    for replacement quota admission.

    ``client.get_httpx_client()`` is the SDK's public surface;
    the CLI never imports httpx directly to construct a Client. The dep
    list in ``cli/pyproject.toml`` enforces this structurally.
    """
    # Lazy SDK imports to keep ``geolens --help`` snappy.
    from geolens.api.datasets import upload_file_ingest_upload_post

    params = (
        {"manifest_dataset_key": manifest_dataset_key}
        if manifest_dataset_key is not None
        else None
    )
    # A large upload can outlast AppState.sdk()'s 30s default;
    # long_request_timeout() raises the bound for the transfer and restores it
    # so later requests on this client keep the short one.
    with long_request_timeout(client) as httpx_client:
        with path.open("rb") as fh:
            files = {"file": (path.name, fh, guess_mime(path))}
            raw = httpx_client.post("/ingest/upload", files=files, params=params)
    return upload_file_ingest_upload_post._build_response(client=client, response=raw)


def build_commit_request(
    *,
    title: str,
    description: Optional[str],
    layer_name: Optional[str] = None,
) -> Any:
    """Construct a ``CommitRequest`` from the publish CLI flags.

    The SDK-generated ``CommitRequest`` model has no ``tags`` field, so
    ``--tags`` rides the post-commit path (``apply_publish_extras``) rather
    than this body.
    ``description`` maps to the model's ``summary`` attribute.
    """
    from geolens.models.commit_request import CommitRequest
    from geolens.types import UNSET

    summary: Any = description if description is not None else UNSET
    return CommitRequest(
        title=title,
        summary=summary,
        layer_name=layer_name if layer_name is not None else UNSET,
    )


def multi_layer_refusal_message(layers: list[dict[str, Any]]) -> str:
    """Build the refusal text listing every layer, so the user can pick one."""
    lines = [
        f"  {entry['name']}"
        + (
            f" ({entry['feature_count']} features)"
            if isinstance(entry["feature_count"], int)
            else ""
        )
        for entry in layers
    ]
    return "This file has more than one layer; pass --layer to choose one:\n" + "\n".join(
        lines
    )


#: Printed under the refusal ``replace`` shares, which has no such option.
_EVERY_LAYER_HINT = (
    "To publish every layer, run this once per layer, or import the file in the "
    "web app, which can make each layer its own dataset."
)


def only_layer_with_features(layers: list[dict[str, Any]]) -> Optional[str]:
    """The one listed layer with features, as the server picks it, or None.

    None when several have features or none has, when any count is unknown, and
    when the name isn't unique.
    """
    if not all(
        isinstance(entry["feature_count"], int) and entry["feature_count"] >= 0
        for entry in layers
    ):
        return None
    filled = [entry["name"] for entry in layers if entry["feature_count"] > 0]
    names = [entry["name"] for entry in layers]
    return filled[0] if len(filled) == 1 and names.count(filled[0]) == 1 else None


def previewed_layers(preview: Any) -> list[dict[str, Any]]:
    """The layers a preview listed; empty unless the file has several."""
    listed = getattr(preview, "layers", None)
    return [
        {"name": item.name, "feature_count": getattr(item, "feature_count", None)}
        for item in (listed if isinstance(listed, list) else [])
    ]


def layer_refusal_message(preview: Any, layer: Optional[str]) -> Optional[str]:
    """Why this preview can't be committed with ``--layer`` as given, or None.

    A commit makes one dataset, so a file with several layers needs a choice
    unless only one of them has features.
    """
    layers = previewed_layers(preview)
    if layer is None:
        if not layers or only_layer_with_features(layers):
            return None
        return f"{multi_layer_refusal_message(layers)}\n{_EVERY_LAYER_HINT}"
    # Rasters, tilesets and point clouds have no layers to choose from.
    only = getattr(preview, "layer_name", None)
    if not isinstance(only, str):
        return "--layer applies only to vector files."
    names = [entry["name"] for entry in layers] or [only]
    if layer in names:
        return None
    return f"This file has no layer {layer!r}. Its layers: {', '.join(names)}"


def plain_table_warning(file: Path, preview: Any) -> Optional[str]:
    """Why a CSV with coordinate or WKT columns publishes without geometry, or None."""
    detected = getattr(preview, "detected_geometry_columns", None)
    if file.suffix.lower() != ".csv" or not hasattr(detected, "to_dict"):
        return None
    found = detected.to_dict()
    y, x, wkt = (found.get(key) for key in ("y_column", "x_column", "wkt_column"))
    names = [*([y, x] if x and y else []), *([wkt] if wkt else [])]
    if not names:
        return None
    rename = (
        f", or, if {wkt} holds longitude/latitude WKT, rename it to wkt and "
        "publish the file again"
        if wkt
        else ""
    )
    return (
        f"{file.name} becomes a table without geometry, although these "
        f"columns look like coordinates or WKT: {', '.join(names)}. To get a map "
        f"layer, import it on the web page and choose the columns there{rename}."
    )


def construct_dataset_url(
    instance: str,
    *,
    dataset_id: Optional[str | UUID],
) -> Optional[str]:
    """The dataset's page, or None while the dataset doesn't exist yet.

    The stored instance is always ``/api``-suffixed
    (``normalize_instance_url`` canonicalizes it that way for credential
    lookup), so using it as-is would print a JSON API endpoint instead of
    the browser page. Drop that one trailing PATH segment — parsed, not string-
    trimmed, so a host literally named ``api`` is untouched.
    """
    return f"{_web_origin(instance)}/datasets/{dataset_id}" if dataset_id else None


def queued_text(kind: str, job_id: str | UUID) -> str:
    return f"{kind} queued as job {job_id}. Check it with: geolens status --job {job_id}"


def job_failed_text(kind: str, job_id: str | UUID, error: Optional[str]) -> str:
    """Why a job failed, or where to read it when the reply gave no reason."""
    if error:
        return f"{kind} job {job_id} failed: {error}"
    return f"{kind} job {job_id} failed. Check it with: geolens status --job {job_id}"


def visibility_text(visibility: str) -> str:
    """Who can see a dataset that was just published."""
    who = {
        "private": "only you and administrators can see it",
        "internal": "every signed-in user can see it",
        "public": "anyone can see it",
        "restricted": "only the groups it is shared with can see it",
    }.get(visibility)
    return f"Visibility: {visibility}" + (f" ({who})" if who else "")


def dataset_visibility(client: Any, dataset_id: str) -> Optional[str]:
    """The dataset's visibility, or None when it can't be read."""
    from geolens.api.datasets import get_single_dataset_datasets_dataset_id_get

    transport = client.get_httpx_client()
    original_timeout = transport.timeout
    transport.timeout = _SNAPSHOT_REQUEST_TIMEOUT_SECONDS
    try:
        response = get_single_dataset_datasets_dataset_id_get.sync_detailed(
            dataset_id=UUID(dataset_id), client=client
        )
        return str(response.parsed.visibility)
    except Exception:  # broad: a courtesy read must not fail finished work
        return None
    finally:
        transport.timeout = original_timeout


def _web_origin(instance: str) -> str:
    """Strip the canonical trailing ``/api`` path segment for display URLs."""
    parts = urlsplit(instance.rstrip("/"))
    if not parts.scheme or not parts.netloc:
        # Not a parseable absolute URL — leave it alone rather than mangle it.
        return instance.rstrip("/")
    path = parts.path.rstrip("/")
    if path.endswith("/api"):
        path = path[: -len("/api")]
    elif path == "/api":
        path = ""
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def reported_status(status: str | None, reason: str | None) -> str:
    """The ``status`` to report for a wait that ended without a dataset.

    ``unreadable`` when a failed read ended it, even after earlier reads
    succeeded: the job may have moved on from the last status seen.
    """
    if status is None or reason in ("network_error", "poll_failed", "token_expired"):
        return "unreadable"
    return status


@dataclass(frozen=True)
class PollOutcome:
    """Result of a ``resolve_dataset_id`` poll.

    A bare ``Optional[str]`` would collapse a timeout, a terminal job status,
    a transient poll failure and an expired token into the same ``None``, and a
    second request to find out which could disagree with what actually stopped
    this poll. This type carries the real reason.

    ``dataset_id`` is set only on success, in which case every other field
    is None. Otherwise ``stopped_because`` explains why there is no
    dataset_id:

    - ``"terminal"``: the job reached a status in
      ``_TERMINAL_NO_DATASET_STATUSES`` (failed/cancelled/fanned_out) —
      ``status`` carries which one.
    - ``"timeout"``: the deadline was reached while the job was still
      pending/running — ``status`` carries the last status read.
    - ``"network_error"``: ``follow_accepted_job()`` could not reach the server.
    - ``"token_expired"``: a job-status request came back 401/403.
    - ``"poll_failed"``: a job-status request failed some other way (a
      non-200/401/403 status, or a response body that could not be parsed)
      — ``detail`` names the failure (an HTTP status or error text), and
      ``http_status`` carries the numeric status when the failure was a
      real HTTP response, so a caller can pick EXIT_SERVER for a 5xx over
      EXIT_GENERIC (see ``_sdk_helpers.unwrap()``) and scripts can see a server
      outage. ``None`` when there was no real response to classify (an invalid
      job id). ``unreadable`` marks a reply the SDK could not parse.
    """

    dataset_id: Optional[str] = None
    status: Optional[str] = None
    # The failed job's own reason.
    error_message: Optional[str] = None
    stopped_because: Optional[str] = None
    detail: Optional[str] = None
    http_status: Optional[int] = None
    unreadable: bool = False

    @property
    def poll_failed_exit_code(self) -> int:
        """Exit code for a "poll_failed" outcome, as ``_sdk_helpers.unwrap()``
        maps statuses. An unreadable reply about an accepted job is a server
        error whatever its status."""
        if self.unreadable:
            return EXIT_SERVER
        return poll_failed_exit_code(self.http_status)


def poll_failed_exit_code(http_status: Optional[int]) -> int:
    """Exit code for a "poll_failed" PollOutcome.

    Mirrors the status-to-exit-code matrix ``_sdk_helpers.unwrap()`` already
    uses for every other SDK response in this CLI: 5xx maps to EXIT_SERVER,
    anything else to EXIT_GENERIC. 401/403 never reach here — the poll
    reports those as "token_expired", not "poll_failed" — and a missing
    ``http_status`` (an invalid job id) has no server-error signal to
    preserve, so it falls back to generic.
    """
    if http_status is not None and 500 <= http_status <= 599:
        return EXIT_SERVER
    return EXIT_GENERIC


def resolve_dataset_id(
    client: Any,
    job_id: str | UUID,
    *,
    interval: float = _DEFAULT_POLL_INTERVAL_SECONDS,
    timeout: float = _DEFAULT_POLL_TIMEOUT_SECONDS,
    sleep: Any = time.sleep,
    monotonic: Any = time.monotonic,
) -> PollOutcome:
    """Poll ``GET /jobs/{job_id}`` until the dataset_id materializes.

    Returns a ``PollOutcome``; ``stopped_because`` says why there is no
    dataset_id, from this poll rather than a follow-up read.

    A single poll request timing out (the 5s per-request bound) is retried
    instead of aborting, since a slow ``GET /jobs/{job_id}`` does not mean the
    operation is unhealthy; the caller's ``timeout`` deadline has the final say.
    Only when that deadline is reached while a request is timing out does this
    exit ``typer.Exit(EXIT_NETWORK)`` naming the deadline. A real network
    failure (connection refused/reset) exits immediately.

    ``sleep`` and ``monotonic`` are injectable so tests can run with zero
    real-time delay.
    """
    from geolens.api.admin import get_job_status_jobs_job_id_get
    from geolens.models.problem_detail import ProblemDetail

    # The SDK's job-status function takes a UUID; callers may pass a string.
    if not isinstance(job_id, UUID):
        try:
            uuid_arg = UUID(str(job_id))
        except ValueError:
            return PollOutcome(
                stopped_because="poll_failed", detail=f"invalid job id: {job_id!r}"
            )
    else:
        uuid_arg = job_id

    last_status: Optional[str] = None
    transport = client.get_httpx_client()
    original_timeout = transport.timeout
    # A caller-supplied `timeout` (or analysis materialize's POLL_FOREVER) can
    # far exceed the 30s default, and the deadline below is only checked between
    # polls. Each poll request is therefore bound to
    # _SNAPSHOT_REQUEST_TIMEOUT_SECONDS so one stalled connection cannot outlive
    # --wait. Restored unconditionally, since publish()'s --tags/--collection
    # stage and materialize's follow-up read reuse this client.
    transport.timeout = min(timeout, _SNAPSHOT_REQUEST_TIMEOUT_SECONDS)
    try:
        deadline = monotonic() + timeout
        while monotonic() < deadline:
            # call_sdk maps a network failure (connection refused/reset) to
            # EXIT_NETWORK (4) instead of a raw httpx traceback. A per-request
            # timeout is routine under load, so poll_until() retries it until
            # this loop's own deadline passes.
            try:
                resp = poll_until(
                    lambda: call_sdk(
                        get_job_status_jobs_job_id_get.sync_detailed,
                        job_id=uuid_arg,
                        client=client,
                        reraise_timeout=True,
                        raise_unreadable=True,
                    ),
                    deadline=deadline,
                    interval=interval,
                    sleep=sleep,
                    monotonic=monotonic,
                )
            except UnreadableReply as exc:
                if exc.status_code in (401, 403):
                    return PollOutcome(
                        status=last_status, stopped_because="token_expired"
                    )
                return PollOutcome(
                    status=last_status,
                    stopped_because="poll_failed",
                    detail=(
                        "unreadable reply"
                        if exc.status_code is None
                        else f"HTTP {exc.status_code}, unreadable reply"
                    ),
                    http_status=exc.status_code,
                    unreadable=True,
                )
            except PollDeadlineExceeded:
                typer.secho(
                    f"Request timed out repeatedly; giving up after the "
                    f"{timeout:.0f}s deadline.",
                    fg="red",
                    err=True,
                )
                raise typer.Exit(EXIT_NETWORK) from None
            code = int(resp.status_code)
            if code in (401, 403):
                return PollOutcome(status=last_status, stopped_because="token_expired")
            if code != JOB_STATUS_OK_STATUS:
                # Any other non-200 gives up rather than spend the deadline
                # retrying. http_status lets the caller pick EXIT_SERVER for a
                # 5xx.
                return PollOutcome(
                    status=last_status,
                    stopped_because="poll_failed",
                    detail=f"HTTP {code}",
                    http_status=code,
                )
            if isinstance(resp.parsed, ProblemDetail):
                return PollOutcome(
                    status=last_status,
                    stopped_because="poll_failed",
                    detail=resp.parsed.detail or "unexpected response body",
                )
            parsed = resp.parsed
            status = getattr(parsed, "status", None)
            dataset_id = getattr(parsed, "dataset_id", None)
            last_status = status
            if dataset_id:
                return PollOutcome(dataset_id=str(dataset_id), status=status)
            if status in _TERMINAL_NO_DATASET_STATUSES:
                error = getattr(parsed, "error_message", None)
                return PollOutcome(
                    status=status,
                    stopped_because="terminal",
                    error_message=describe_failure_reason(error)
                    if isinstance(error, str) and error
                    else None,
                )
            # Capped to the time remaining so a long interval cannot oversleep
            # the deadline.
            remaining = deadline - monotonic()
            if remaining <= 0:
                break
            sleep(min(interval, remaining))
        return PollOutcome(status=last_status, stopped_because="timeout")
    finally:
        transport.timeout = original_timeout


def follow_accepted_job(client: Any, job_id: str | UUID, **kwargs: Any) -> PollOutcome:
    """``resolve_dataset_id()`` for a job the server accepted.

    A network failure becomes a ``"network_error"`` outcome, so the caller still
    reports the job id. The error itself is already printed.
    """
    try:
        return resolve_dataset_id(client, job_id, **kwargs)
    except typer.Exit as exc:
        if exc.exit_code != EXIT_NETWORK:
            raise
        return PollOutcome(stopped_because="network_error")


def is_duplicate_commit_response(resp: Any) -> bool:
    """Return True iff the commit response is the "already processed" path.

    Defensive on both 400 and 409 because the backend currently uses 400
    (router.py:593-597) but the SDK parses both. Detail-text matching
    avoids false positives from other 400s (e.g., body validation).
    """
    from geolens.models.problem_detail import ProblemDetail

    sc = int(resp.status_code)
    if sc not in COMMIT_DUPLICATE_STATUSES:
        return False
    parsed = resp.parsed
    if not isinstance(parsed, ProblemDetail):
        return False
    detail = (parsed.detail or "").lower()
    return _DUPLICATE_DETAIL_NEEDLE in detail


def handle_commit_already_processed(job_id: str, output: Any) -> None:
    """Commit is not idempotent. Print + exit cleanly."""
    output.error(
        f"Job {job_id} was already committed. See what became of it with: "
        f"geolens status --job {job_id}. Publishing the file again would import it twice."
    )
    raise typer.Exit(EXIT_GENERIC)


def _split_tags(tags_csv: str) -> list[str]:
    """Split a comma-separated tag list, trimming blanks and duplicates."""
    seen: set[str] = set()
    out: list[str] = []
    for raw in tags_csv.split(","):
        tag = raw.strip()
        key = tag.lower()
        if not tag or key in seen:
            continue
        seen.add(key)
        out.append(tag)
    return out


def _resolve_record_id(client: Any, dataset_id: str) -> UUID | str:
    """Fetch the dataset's parent catalog record id.

    The keyword API is record-scoped and ``Dataset.id != Dataset.record_id``
    — posting the dataset id returns 404 "Record not found" on
    every tagged publish. Returns a UUID, or a failure description string.
    """
    from geolens.api.datasets import (
        get_single_dataset_datasets_dataset_id_get as _get,
    )

    resp = call_sdk(_get.sync_detailed, dataset_id=UUID(dataset_id), client=client)
    record_id = getattr(resp.parsed, "record_id", None)
    if int(resp.status_code) != 200 or record_id is None:
        return f"record lookup failed: HTTP {int(resp.status_code)}"
    return record_id


def _apply_tags(client: Any, dataset_id: str, tags_csv: str) -> list[str]:
    """POST each tag as a record keyword. Returns failure descriptions."""
    from geolens.api.records import (
        create_keyword_endpoint_records_record_id_keywords_post as _kw,
    )
    from geolens.models.keyword_create import KeywordCreate

    record_id = _resolve_record_id(client, dataset_id)
    if isinstance(record_id, str):
        return [record_id]

    failures: list[str] = []
    for tag in _split_tags(tags_csv):
        resp = call_sdk(
            _kw.sync_detailed,
            record_id=record_id,
            client=client,
            body=KeywordCreate(keyword=tag),
        )
        if int(resp.status_code) != 201:
            failures.append(f"tag {tag!r}: HTTP {int(resp.status_code)}")
    return failures


def _resolve_collection_id(client: Any, collection_ref: str) -> UUID | str:
    """Resolve --collection to a collection id.

    Accepts a UUID directly; otherwise matches the collection NAME
    (case-insensitive, exact). Returns a UUID on success or a failure
    description string.
    """
    try:
        return UUID(collection_ref)
    except ValueError:
        pass

    from geolens.api.datasets import (
        list_collections_endpoint_catalog_collections_get as _list,
    )

    wanted = collection_ref.strip().lower()
    matches: list[UUID] = []
    skip = 0
    page = 100
    while True:
        resp = call_sdk(_list.sync_detailed, client=client, skip=skip, limit=page)
        if int(resp.status_code) != 200 or resp.parsed is None:
            return f"collection lookup failed: HTTP {int(resp.status_code)}"
        collections = getattr(resp.parsed, "collections", []) or []
        matches.extend(c.id for c in collections if c.name.strip().lower() == wanted)
        if len(collections) < page:
            break
        skip += page
    if not matches:
        return f"collection {collection_ref!r} not found (pass its id or exact name)"
    if len(matches) > 1:
        return f"collection name {collection_ref!r} is ambiguous ({len(matches)} matches) — pass its id"
    return matches[0]


def _apply_collection(client: Any, dataset_id: str, collection_ref: str) -> list[str]:
    """Add the dataset to the referenced collection. Returns failures."""
    from geolens.api.datasets import (
        add_datasets_endpoint_catalog_collections_collection_id_datasets_post as _add,
    )
    from geolens.models.collection_add_datasets_request import (
        CollectionAddDatasetsRequest,
    )

    resolved = _resolve_collection_id(client, collection_ref)
    if isinstance(resolved, str):
        return [resolved]
    resp = call_sdk(
        _add.sync_detailed,
        collection_id=resolved,
        client=client,
        body=CollectionAddDatasetsRequest(dataset_ids=[UUID(dataset_id)]),
    )
    if int(resp.status_code) != 200:
        return [f"collection add: HTTP {int(resp.status_code)}"]
    return []


def _guard(label: str, run: Any) -> list[str]:
    """Run one post-commit extra, converting ANY raise into a failure line.

    ``call_sdk`` maps httpx timeouts/network errors to
    ``typer.Exit(EXIT_NETWORK)``. Propagating that from here would abort
    the command before the dataset URL and job id are printed — losing the
    recovery info for a dataset that WAS created. Every failure becomes
    data instead, so ``apply_publish_extras`` never raises.
    """
    try:
        return run()
    except Exception as exc:  # noqa: BLE001 — see docstring: nothing may escape
        if isinstance(exc, typer.Exit):
            # call_sdk already printed the cause (e.g. "Network error: ...").
            return [f"{label}: request failed (exit code {exc.exit_code})"]
        return [f"{label}: {type(exc).__name__}: {exc}"]


def apply_publish_extras(
    client: Any,
    dataset_id: str,
    tags_csv: Optional[str],
    collection_ref: Optional[str],
) -> list[str]:
    """Apply post-commit --tags / --collection. Returns failure descriptions.

    Never raises. The dataset already exists by the time this runs — callers
    must report failures WITHOUT implying the publish itself failed, then
    exit non-zero so scripts notice the partial result.

    The caller's non-zero exit is deliberately EXIT_GENERIC even for
    transport failures: re-running `publish` would upload the file again
    and create a DUPLICATE dataset, so this must not look retryable the
    way EXIT_NETWORK does.
    """
    failures: list[str] = []
    if tags_csv:
        failures.extend(
            _guard("tags", lambda: _apply_tags(client, dataset_id, tags_csv))
        )
    if collection_ref:
        failures.extend(
            _guard(
                "collection",
                lambda: _apply_collection(client, dataset_id, collection_ref),
            )
        )
    return failures
