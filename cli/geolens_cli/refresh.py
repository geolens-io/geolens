# SPDX-License-Identifier: Apache-2.0
"""Dataset refresh and source-status helpers."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import quote
from uuid import UUID

import typer
from rich.table import Table
from rich.text import Text

from ._sdk_helpers import (
    EXIT_AUTH,
    EXIT_GENERIC,
    EXIT_NETWORK,
    EXIT_SERVER,
    PollDeadlineExceeded,
    UnreadableReply,
    WorkOutcomeUnknown,
    call_sdk,
    call_sdk_with_reauth,
    poll_until,
    require_parsed_error,
    submit_work,
    unwrap,
)
from .output import escape_controls

REFRESH_ACCEPTED_STATUS = 202
DATASET_STATUS_OK = 200
JOB_STATUS_OK = 200
REFRESH_RUNS_STATUS_OK = 200
DEFAULT_POLL_INTERVAL_SECONDS = 1.0


@dataclass(frozen=True)
class RefreshRequestError(Exception):
    """A refresh refusal translated into a stable CLI message and exit code."""

    message: str
    exit_code: int = EXIT_GENERIC
    code: str | None = None


@dataclass(frozen=True)
class RefreshPollResult:
    """Terminal (or timed-out) state observed through ``GET /jobs/{id}``.

    ``status`` is ``"unreadable"`` when a status read failed and ended the wait
    while the accepted work may go on. Then ``exit_code`` is the command's exit
    code and ``stopped_because`` says why, in ``publish.PollOutcome``'s terms.
    ``error_printed`` means the failed read already printed an error.
    """

    status: str
    error_message: str | None = None
    verification: dict[str, Any] | None = None
    run_id: str | None = None
    # The dataset a finished job made or changed.
    dataset_id: str | None = None
    exit_code: int | None = None
    stopped_because: str | None = None
    error_printed: bool = False

    @property
    def succeeded(self) -> bool:
        return self.status in {"complete", "succeeded"}


def _unreadable_poll(
    exc: UnreadableReply | typer.Exit, run_id: str | None = None
) -> RefreshPollResult:
    """The result of a wait that a failed status read ended."""
    if isinstance(exc, UnreadableReply):
        code = EXIT_AUTH if exc.status_code in (401, 403) else EXIT_SERVER
        reason = "unreadable_reply"
    else:
        code = exc.exit_code
        reason = "network_error" if code == EXIT_NETWORK else "poll_failed"
    if code == EXIT_AUTH:
        reason = "token_expired"
    return RefreshPollResult(
        status="unreadable",
        run_id=run_id,
        exit_code=code,
        stopped_because=reason,
        error_printed=isinstance(exc, typer.Exit),
    )


REVIEW_REASON_SENTENCES: dict[str, str] = {
    "arcgis_id_coverage_unavailable": (
        "The ArcGIS service did not report which feature ids it holds, so the "
        "result could not be checked for gaps."
    ),
    "arcgis_source_membership_changed": (
        "The ArcGIS service's feature membership changed since the last refresh."
    ),
    "coordinate_dimension_reduced": "The geometries lose a coordinate dimension.",
    "destructive_schema_change": "Columns would be removed or change type.",
    "empty_result": "The replacement has no rows but the dataset does.",
    "geometry_type_changed": "The geometry type changes.",
    "live_data_changed": (
        "Features were edited while the replacement ran; publishing it would "
        "discard those edits."
    ),
    "source_count_unavailable": "The source did not report a row count to compare against.",
    "srid_changed": "The coordinate reference system (SRID) changes.",
}


def review_reason_sentence(reason: str) -> str:
    """One reason code as a sentence; an unknown code reads as its own words."""
    return REVIEW_REASON_SENTENCES.get(reason, reason.replace("_", " ").capitalize() + ".")


def blocked_review_reasons(poll: RefreshPollResult) -> list[str]:
    """Review reason codes recorded on a blocked run's verification."""
    reasons = (poll.verification or {}).get("review_reasons") or []
    return [str(reason) for reason in reasons]


def blocked_guidance(dataset_id: UUID, poll: RefreshPollResult) -> list[str]:
    """Lines telling the user why a run is blocked and how to accept it."""
    lines = [review_reason_sentence(reason) for reason in blocked_review_reasons(poll)]
    if poll.run_id is not None:
        lines.append(
            f"Accept with: geolens refresh {dataset_id} --accept-blocked-run {poll.run_id}"
        )
    return lines


_REFUSAL_MESSAGES: dict[str, str] = {
    "refresh_not_applicable": (
        "This dataset's origin does not support refresh. Replace its data "
        "through re-upload, or re-run 'geolens apply' with an updated "
        "manifest."
    ),
    "origin_unavailable": (
        "This dataset's stored source binding is incomplete, so GeoLens "
        "cannot tell what to refresh from. Import it again through the flow "
        "it came from to record a complete one."
    ),
    "dataset_busy": (
        "A refresh or re-upload is already running for this dataset. Wait for "
        "it to finish, then try again."
    ),
    "origin_changed": (
        "The dataset's source changed while the refresh was being queued. "
        "Check its current status, then try again."
    ),
    "credential_store_unavailable": (
        "GeoLens cannot securely hand the service credential to a worker. "
        "Ask an operator to check the shared credential store, then try again."
    ),
    "invalid_service_token": (
        "GeoLens rejected the service token. Supply a token that meets the "
        "service's credential policy and try again."
    ),
}


# The code the server stores instead of a failure it did not compose
# (`backend/app/core/failure_reason.py`). Same vocabulary as
# `frontend/src/lib/failure-reason.ts`.
INTERNAL_FAILURE_REASON = "internal_error"

FAILURE_REASON_MESSAGES: dict[str, str] = {
    INTERNAL_FAILURE_REASON: (
        "The job failed for a reason the server could not report safely. "
        "Ask an operator to check the server log for this job."
    ),
}


def describe_failure_reason(reason: str) -> str:
    """The stored reason, or the sentence it stands for when it is a code."""
    return FAILURE_REASON_MESSAGES.get(reason, reason)


def start_refresh(
    client: Any,
    dataset_id: UUID,
    token: str | None = None,
    *,
    auth: Any = None,
    accept_blocked_run_id: UUID | None = None,
    instance: str | None = None,
    credential_kind: str | None = None,
    credential_provenance: str | None = None,
    on_reauthenticated: Callable[[Any], None] | None = None,
) -> Any:
    """Dispatch a refresh through the generated SDK.

    The request may carry one transient credential and an exact blocked-run
    acceptance. The source pointer and trigger remain server-owned.
    ``WorkOutcomeUnknown`` means the refresh may have started.
    """
    from geolens.api.datasets_refresh import (
        refresh_dataset_datasets_dataset_id_refresh_post as refresh_endpoint,
    )

    kwargs: dict[str, Any] = {"dataset_id": dataset_id, "client": client}
    if token is not None or auth is not None or accept_blocked_run_id is not None:
        from geolens.models.dataset_refresh_request import DatasetRefreshRequest

        body_kwargs: dict[str, Any] = {}
        if token is not None:
            body_kwargs["token"] = token
        if auth is not None:
            body_kwargs["auth"] = auth
        if accept_blocked_run_id is not None:
            body_kwargs["accept_blocked_run_id"] = accept_blocked_run_id
        kwargs["body"] = DatasetRefreshRequest(**body_kwargs)

    if instance is not None and credential_kind is not None:
        kwargs.update(
            send=call_sdk_with_reauth,
            instance=instance,
            credential_kind=credential_kind,
            credential_provenance=credential_provenance,
            on_reauthenticated=on_reauthenticated,
        )
    try:
        response = submit_work(
            refresh_endpoint.sync_detailed,
            accepted_status=REFRESH_ACCEPTED_STATUS,
            refused=lambda resp: _problem_detail(resp.parsed)[0] in _REFUSAL_MESSAGES,
            **kwargs,
        )
    except WorkOutcomeUnknown as exc:
        if exc.server_error is not None:
            exc.server_error = _redact_secret(exc.server_error, token)
        raise
    if int(response.status_code) != REFRESH_ACCEPTED_STATUS:
        raise _refresh_request_error(response, token=token)
    return unwrap(response, expected=REFRESH_ACCEPTED_STATUS)


def load_refresh_auth(path: Path) -> Any:
    """Load a structured service credential from a local JSON file."""
    from geolens.models.service_auth_request import ServiceAuthRequest

    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Could not read structured credential: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("Structured credential JSON must be an object")
    try:
        return ServiceAuthRequest.from_dict(payload)
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"Invalid structured credential: {exc}") from exc


def _refresh_request_error(
    response: Any, *, token: str | None = None
) -> RefreshRequestError:
    status_code = int(response.status_code)
    code, server_message = _problem_detail(response.parsed)

    if status_code in {401, 403}:
        return RefreshRequestError(
            "Authentication or edit permission is required to refresh this dataset.",
            exit_code=EXIT_AUTH,
            code=code,
        )
    if status_code == 400:
        # Stored URLs are revalidated for SSRF at dispatch time.  Do not repeat
        # the rejected URL (or provider text) into terminal history.
        return RefreshRequestError(
            "GeoLens refused the stored source URL because it failed network-safety "
            "checks. Review or re-import the dataset's source before retrying.",
            code=code,
        )
    if code in _REFUSAL_MESSAGES:
        return RefreshRequestError(
            _REFUSAL_MESSAGES[code],
            exit_code=EXIT_SERVER if status_code >= 500 else EXIT_GENERIC,
            code=code,
        )
    if status_code >= 500:
        return RefreshRequestError(
            _redact_secret(server_message, token)
            if server_message
            else f"GeoLens could not queue the refresh ({status_code}).",
            exit_code=EXIT_SERVER,
            code=code,
        )
    return RefreshRequestError(
        _redact_secret(server_message, token)
        if server_message
        else f"Refresh request failed ({status_code}).",
        code=code,
    )


def _problem_detail(parsed: Any) -> tuple[str | None, str | None]:
    """Return a ProblemDetail's structured ``(code, message)`` defensively."""
    from geolens.models.problem_detail import ProblemDetail

    if not isinstance(parsed, ProblemDetail):
        return None, None
    detail = parsed.detail
    if isinstance(detail, str):
        return None, detail
    if isinstance(detail, Mapping):
        payload = detail
    else:
        to_dict = getattr(detail, "to_dict", None)
        payload = to_dict() if callable(to_dict) else {}
    code = payload.get("code")
    message = payload.get("message")
    return (
        str(code) if code is not None else None,
        str(message) if message is not None else None,
    )


def require_run_polling_sdk() -> None:
    """Refuse up front when the installed SDK cannot follow a run to its end."""
    try:
        from geolens.api.admin import get_job_status_jobs_job_id_get  # noqa: F401
        from geolens.api.datasets import (  # noqa: F401
            list_dataset_refresh_runs_datasets_dataset_id_refresh_runs_get,
        )
    except ImportError as exc:
        raise RefreshRequestError(
            "The installed geolens SDK is too old for --wait. "
            "Upgrade it with `pip install -U geolens geolens-cli`."
        ) from exc


def wait_for_refresh(
    client: Any,
    job_id: str | UUID,
    *,
    token: str | None = None,
    interval: float = DEFAULT_POLL_INTERVAL_SECONDS,
    timeout: float | None = None,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    instance: str | None = None,
    credential_kind: str | None = None,
    credential_provenance: str | None = None,
    on_reauthenticated: Callable[[Any], None] | None = None,
) -> RefreshPollResult:
    """Poll until terminal, or until an explicitly supplied timeout expires.

    With ``instance`` and ``credential_kind`` a stored bearer that expires
    mid-wait is refreshed once; ``on_reauthenticated`` receives the new client.
    A failed status read ends the wait with an ``"unreadable"`` result.
    """
    from geolens.api.admin import get_job_status_jobs_job_id_get

    active_client = client

    def replace_client(replacement: Any) -> None:
        nonlocal active_client
        active_client = replacement
        if on_reauthenticated is not None:
            on_reauthenticated(replacement)

    def fetch_job() -> Any:
        if instance is not None and credential_kind is not None:
            return call_sdk_with_reauth(
                get_job_status_jobs_job_id_get.sync_detailed,
                instance=instance,
                credential_kind=credential_kind,
                credential_provenance=credential_provenance,
                on_reauthenticated=replace_client,
                job_id=uuid_arg,
                client=active_client,
                reraise_timeout=True,
                raise_unreadable=True,
            )
        return call_sdk(
            get_job_status_jobs_job_id_get.sync_detailed,
            job_id=uuid_arg,
            client=active_client,
            reraise_timeout=True,
            raise_unreadable=True,
        )

    uuid_arg = job_id if isinstance(job_id, UUID) else UUID(str(job_id))
    deadline = monotonic() + timeout if timeout is not None else None
    transport = client.get_httpx_client() if deadline is not None else None
    original_timeout = transport.timeout if transport is not None else None
    # An infinite deadline makes transient request timeouts retry for an
    # unbounded --wait while preserving poll_until's deadline contract.
    poll_deadline = deadline if deadline is not None else float("inf")
    status = "pending"
    try:
        while True:
            if deadline is not None:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    return RefreshPollResult(
                        status="timed_out",
                        error_message=(
                            f"Refresh job {job_id} is still {status}; "
                            "check its status later."
                        ),
                    )
                transport.timeout = remaining
            try:
                response = poll_until(
                    fetch_job,
                    deadline=poll_deadline,
                    interval=interval,
                    sleep=sleep,
                    monotonic=monotonic,
                )
                require_parsed_error(response)
                job = unwrap(response, expected=JOB_STATUS_OK)
            except PollDeadlineExceeded:
                return RefreshPollResult(
                    status="timed_out",
                    error_message=(
                        f"Refresh job {job_id} is still {status}; "
                        "check its status later."
                    ),
                )
            except (UnreadableReply, typer.Exit) as exc:
                return _unreadable_poll(exc)
            status = str(getattr(job, "status", "unknown"))
            if status == "complete":
                dataset_id = _value(getattr(job, "dataset_id", None))
                return RefreshPollResult(
                    status=status, dataset_id=str(dataset_id) if dataset_id else None
                )
            if status in {"failed", "cancelled"}:
                error = getattr(job, "error_message", None)
                return RefreshPollResult(
                    status=status,
                    error_message=(
                        describe_failure_reason(_redact_secret(str(error), token))
                        if error
                        else None
                    ),
                )
            if deadline is None:
                sleep(interval)
                continue
            remaining = deadline - monotonic()
            if remaining <= 0:
                return RefreshPollResult(
                    status="timed_out",
                    error_message=(
                        f"Refresh job {job_id} is still {status}; "
                        "check its status later."
                    ),
                )
            sleep(min(interval, remaining))
    finally:
        if transport is not None:
            transport.timeout = original_timeout


def wait_for_refresh_run(
    client: Any,
    dataset_id: UUID,
    run_id: UUID | None,
    *,
    instance: str,
    credential_kind: str,
    credential_provenance: str | None = None,
    token: str | None = None,
    interval: float = DEFAULT_POLL_INTERVAL_SECONDS,
    timeout: float | None = None,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    ingest_job_id: UUID | None = None,
    on_reauthenticated: Callable[[Any], None] | None = None,
) -> RefreshPollResult:
    """Poll until the run is terminal or the optional timeout expires.

    The run is found by ``run_id``, or by the ``ingest_job_id`` that queued it
    when the caller only holds the job (replace and manifest apply). A failed
    history read ends the wait with an ``"unreadable"`` result that keeps the
    run id an earlier read found.
    """
    from geolens.api.datasets import (
        list_dataset_refresh_runs_datasets_dataset_id_refresh_runs_get,
    )

    active_client = client
    deadline = monotonic() + timeout if timeout is not None else None
    status = "pending"
    label = run_id if run_id is not None else f"for job {ingest_job_id}"
    found_run_id = str(run_id) if run_id is not None else None

    def replace_client(replacement: Any) -> None:
        nonlocal active_client
        active_client = replacement
        if on_reauthenticated is not None:
            on_reauthenticated(replacement)

    def fetch() -> Any:
        bounded: list[tuple[Any, Any]] = []

        def bound_client(candidate: Any) -> None:
            if deadline is None:
                return
            transport = candidate.get_httpx_client()
            if any(existing is transport for existing, _ in bounded):
                return
            bounded.append((transport, transport.timeout))
            transport.timeout = max(deadline - monotonic(), 0.001)

        def replace_bounded_client(replacement: Any) -> None:
            replace_client(replacement)
            bound_client(replacement)

        bound_client(active_client)
        try:
            return call_sdk_with_reauth(
                list_dataset_refresh_runs_datasets_dataset_id_refresh_runs_get.sync_detailed,
                instance=instance,
                credential_kind=credential_kind,
                credential_provenance=credential_provenance,
                on_reauthenticated=replace_bounded_client,
                dataset_id=dataset_id,
                limit=50,
                client=active_client,
                reraise_timeout=True,
                raise_unreadable=True,
            )
        finally:
            for transport, original_timeout in bounded:
                transport.timeout = original_timeout

    while True:
        if deadline is not None and monotonic() >= deadline:
            return RefreshPollResult(
                status="timed_out",
                error_message=f"Refresh run {label} is still {status}; check it later.",
                run_id=found_run_id,
            )
        poll_deadline = deadline if deadline is not None else float("inf")
        try:
            response = poll_until(
                fetch,
                deadline=poll_deadline,
                interval=interval,
                sleep=sleep,
                monotonic=monotonic,
            )
            require_parsed_error(response)
            page = unwrap(response, expected=REFRESH_RUNS_STATUS_OK)
        except PollDeadlineExceeded:
            return RefreshPollResult(
                status="timed_out",
                error_message=f"Refresh run {label} is still {status}; check it later.",
                run_id=found_run_id,
            )
        except (UnreadableReply, typer.Exit) as exc:
            return _unreadable_poll(exc, found_run_id)
        run = next(
            (
                candidate
                for candidate in page.runs
                if (
                    candidate.id == run_id
                    if run_id is not None
                    else _value(getattr(candidate, "ingest_job_id", None)) == ingest_job_id
                )
            ),
            None,
        )
        if run is None:
            raise RefreshRequestError(
                f"Refresh run {label} was not found in this dataset's history."
            )
        found_run_id = str(run.id)
        status = str(run.status)
        verification_value = _value(getattr(run, "verification", None))
        verification = (
            verification_value.to_dict()
            if callable(getattr(verification_value, "to_dict", None))
            else verification_value
            if isinstance(verification_value, dict)
            else None
        )
        if status == "succeeded":
            return RefreshPollResult(
                status=status, verification=verification, run_id=found_run_id
            )
        if status in {"failed", "cancelled", "blocked"}:
            error = _value(getattr(run, "error_message", None))
            return RefreshPollResult(
                status=status,
                error_message=(
                    describe_failure_reason(_redact_secret(str(error), token))
                    if error
                    else None
                ),
                verification=verification,
                run_id=found_run_id,
            )
        if deadline is None:
            sleep(interval)
            continue
        remaining = deadline - monotonic()
        if remaining <= 0:
            return RefreshPollResult(
                status="timed_out",
                error_message=f"Refresh run {label} is still {status}; check it later.",
                run_id=found_run_id,
            )
        sleep(min(interval, remaining))


def read_retention_paused(client: Any, job_id: UUID | str) -> dict[str, Any] | None:
    """The row retention rule that finished job ``job_id`` paused by replacing
    its dataset's data, as ``column`` and ``days``, or None.

    Also None when the status can't be read, since the replacement itself
    succeeded.
    """
    from geolens.api.admin import get_job_status_jobs_job_id_get

    try:
        response = get_job_status_jobs_job_id_get.sync_detailed(
            job_id=UUID(str(job_id)), client=client
        )
        job = response.parsed
        if hasattr(job, "retention_paused"):
            column, days = job.retention_paused.column, job.retention_paused.days
        else:
            # An SDK released before the field keeps it here, unparsed.
            paused = job.additional_properties["retention_paused"]
            column, days = paused["column"], paused["days"]
        return {"column": str(column), "days": int(days)}
    except Exception:  # broad: a courtesy read must not fail finished work
        return None


def retention_paused_text(paused: Mapping[str, Any]) -> str:
    return (
        "Row retention was paused: the new data has rows older than the "
        f"{paused['days']} days it keeps by {paused['column']}. No row was deleted. "
        "To turn it on again, save the rule under Structure > Retention on the "
        "dataset's page."
    )


def _redact_secret(message: str, secret: str | None) -> str:
    """Keep a supplied token out of an upstream failure message."""
    if not secret:
        return message
    redacted = message.replace(secret, "[REDACTED]")
    encoded = quote(secret, safe="")
    if encoded != secret:
        redacted = redacted.replace(encoded, "[REDACTED]")
    return redacted


def refresh_payload(response: Any, poll: RefreshPollResult | None = None) -> dict:
    """Serialize the dispatch response with an optional terminal status."""
    to_dict = getattr(response, "to_dict", None)
    payload = (
        to_dict()
        if callable(to_dict)
        else {
            key: getattr(response, key, None)
            for key in (
                "run_id",
                "job_id",
                "dataset_id",
                "origin_kind",
                "trigger",
                "status",
                "message",
            )
        }
    )
    if poll is not None:
        payload["status"] = poll.status
        if poll.error_message:
            payload["error_message"] = poll.error_message
        if poll.stopped_because:
            payload["stopped_because"] = poll.stopped_because
        if poll.verification is not None:
            payload["verification"] = poll.verification
    return payload


def fetch_dataset_status(
    client: Any,
    dataset_id: UUID,
    *,
    instance: str | None = None,
    credential_kind: str | None = None,
    credential_provenance: str | None = None,
) -> Any:
    """Read the generated dataset detail model used by ``geolens status``.

    ``instance`` is optional so existing callers are
    unaffected — pass it to refresh-retry once on 401 instead of
    hard-failing on an access token that expired since login.

    ``credential_kind`` (from the
    ``GeolensClient`` returned by ``AppState.sdk()`` / ``make_client()``)
    is required alongside ``instance`` to enable the retry — it gates
    the refresh attempt to a bearer-token client. See
    ``_sdk_helpers.call_sdk_with_reauth``.

    ``credential_provenance`` is forwarded
    the same way — see ``call_sdk_with_reauth``'s own docstring for why
    "bearer" alone is not enough to justify spending a stored refresh
    token.
    """
    from geolens.api.datasets import get_single_dataset_datasets_dataset_id_get

    if instance is not None and credential_kind is not None:
        response = call_sdk_with_reauth(
            get_single_dataset_datasets_dataset_id_get.sync_detailed,
            instance=instance,
            credential_kind=credential_kind,
            credential_provenance=credential_provenance,
            dataset_id=dataset_id,
            client=client,
        )
    else:
        response = call_sdk(
            get_single_dataset_datasets_dataset_id_get.sync_detailed,
            dataset_id=dataset_id,
            client=client,
        )
    return unwrap(response, expected=DATASET_STATUS_OK)


def fetch_job_status(
    client: Any,
    job_id: UUID,
    *,
    instance: str,
    credential_kind: str,
    credential_provenance: str | None,
) -> Any:
    """Read one import job, refreshing an expired login once."""
    from geolens.api.admin import get_job_status_jobs_job_id_get

    response = call_sdk_with_reauth(
        get_job_status_jobs_job_id_get.sync_detailed,
        instance=instance,
        credential_kind=credential_kind,
        credential_provenance=credential_provenance,
        job_id=job_id,
        client=client,
    )
    return unwrap(response, expected=JOB_STATUS_OK)


def job_status_payload(job: Any, *, web_origin: str) -> dict[str, Any]:
    dataset_id = _value(getattr(job, "dataset_id", None))
    error = _value(getattr(job, "error_message", None))
    return {
        "job_id": str(job.id),
        "status": str(job.status),
        "dataset_id": str(dataset_id) if dataset_id else None,
        "dataset_url": f"{web_origin}/datasets/{dataset_id}" if dataset_id else None,
        "error_message": describe_failure_reason(error) if error else None,
    }


def render_job_status(console: Any, payload: Mapping[str, Any]) -> None:
    table = Table(title="Job status", show_header=False)
    table.add_column("FIELD", style="bold")
    table.add_column("VALUE", overflow="fold")
    for label, key in (
        ("Job", "job_id"),
        ("Status", "status"),
        ("Dataset", "dataset_url"),
        ("Error", "error_message"),
    ):
        if payload.get(key):
            table.add_row(label, Text(escape_controls(payload[key])))
    console.print(table)


def dataset_status_payload(dataset: Any) -> dict[str, Any]:
    """Select stable source-status fields from ``DatasetResponse``."""
    return {
        "dataset_id": str(dataset.id),
        "title": dataset.title,
        "status": _value(getattr(dataset, "record_status", None)),
        "origin": _value(getattr(dataset, "origin", None)),
        "source_freshness": _value(getattr(dataset, "source_freshness", None)),
        "source_health": _value(getattr(dataset, "source_health", None)),
        "source_health_detail": _value(getattr(dataset, "source_health_detail", None)),
        "last_refreshed_at": _value(getattr(dataset, "last_refreshed_at", None)),
        "last_checked_at": _value(getattr(dataset, "last_checked_at", None)),
        "update_frequency": _value(getattr(dataset, "update_frequency", None)),
    }


def _value(value: Any) -> Any:
    from geolens.types import Unset

    if isinstance(value, datetime):
        return value.isoformat()
    return None if isinstance(value, Unset) else value


def render_dataset_status(console: Any, payload: Mapping[str, Any]) -> None:
    """Render one dataset as a terminal-width-safe source-status table."""
    table = Table(title="Dataset status", show_header=False)
    table.add_column("FIELD", style="bold")
    table.add_column("VALUE", overflow="fold")

    health = _display(payload.get("source_health"))
    if payload.get("source_health_detail"):
        health = f"{health} ({payload['source_health_detail']})"
    rows = (
        (
            "Dataset",
            f"{payload.get('title') or '(untitled)'} ({payload['dataset_id']})",
        ),
        ("Status", _display(payload.get("status"))),
        ("Origin", _display(payload.get("origin"))),
        ("Freshness", _display(payload.get("source_freshness"))),
        ("Health", health),
        ("Last refreshed", _display(payload.get("last_refreshed_at"))),
        ("Last checked", _display(payload.get("last_checked_at"))),
        ("Update frequency", _display(payload.get("update_frequency"))),
    )
    for label, value in rows:
        table.add_row(label, Text(escape_controls(value)))
    console.print(table)


def _display(value: Any) -> str:
    if value is None or value == "":
        return "—"
    isoformat = getattr(value, "isoformat", None)
    return isoformat() if callable(isoformat) else str(value)
