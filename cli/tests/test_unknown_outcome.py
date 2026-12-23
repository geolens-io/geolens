# SPDX-License-Identifier: Apache-2.0
"""A command whose request may have started work keeps what it knows.

When the reply can't be read, the command exits 5, names every id it holds,
says to check before retrying and never prints the reply's body. A lost reply
exits 4 with the same ids and advice, and a readable 5xx exits 5 with them. A
status read that fails later keeps the ids too. These tests go through the generated SDK's
own parser, so a reply fails the way it does in the field.
"""

from __future__ import annotations

import ast
import functools
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import httpx
import pytest

import geolens
from geolens_cli import auth as _auth
from geolens_cli import publish as _publish
from geolens_cli import refresh as _refresh
from geolens_cli._sdk_helpers import (
    EXIT_AUTH,
    EXIT_GENERIC,
    EXIT_NETWORK,
    EXIT_SERVER,
    WorkOutcomeUnknown,
    make_client,
)
from geolens_cli.main import app

from .sdk_fake import FakeGeoLens

INSTANCE = "https://geolens.example.org/api"
DATASET = "00000000-0000-0000-0000-0000000000d1"
JOB = "00000000-0000-0000-0000-0000000000a1"
RUN = "00000000-0000-0000-0000-0000000000b1"
BODY = "reply-body-marker"
NOW = "2026-01-01T00:00:00Z"

COMMIT = f"POST /ingest/commit/{JOB}"
REFRESH = f"POST /datasets/{DATASET}/refresh"
REUPLOAD = f"POST /datasets/{DATASET}/reupload/{JOB}/commit"
MATERIALIZE = f"POST /datasets/{DATASET}/analysis/materialize/"
JOB_STATUS = f"GET /jobs/{JOB}"
RUNS = f"GET /datasets/{DATASET}/refresh-runs"


def html(status: int) -> httpx.Response:
    return httpx.Response(status, text=f"<html>{BODY}</html>")


def problem(status: int) -> tuple[int, dict]:
    return status, {"title": "Error", "status": status, "detail": "Refused."}


def lost(error: type[httpx.RequestError]):
    def reply(_request):
        raise error("no reply")

    return reply


def in_turn(*replies):
    remaining = list(replies)

    def reply(request):
        value = remaining.pop(0)
        return value(request) if callable(value) else value

    return reply


def job_status(status: str, dataset_id: str | None = None, error: str | None = None):
    return {
        "id": JOB,
        "status": status,
        "dataset_id": dataset_id,
        "source_filename": None,
        "error_message": error,
        "can_retry": False,
        "retry_reason": None,
        "started_at": None,
        "completed_at": None,
        "created_at": NOW,
    }


def runs(status: str, run_id: str = RUN) -> dict:
    run = {
        "id": run_id,
        "dataset_id": DATASET,
        "ingest_job_id": JOB,
        "origin_kind": "service",
        "trigger": "api",
        "status": status,
        "started_at": NOW,
    }
    return {"runs": [run], "total": 1}


@pytest.fixture
def server(monkeypatch, tmp_xdg_home) -> FakeGeoLens:
    fake = FakeGeoLens(INSTANCE)
    monkeypatch.setenv("GEOLENS_INSTANCE", INSTANCE)
    monkeypatch.setenv("GEOLENS_TOKEN", fake.token)
    monkeypatch.setattr(
        geolens,
        "GeolensClient",
        functools.partial(
            geolens.GeolensClient,
            httpx_args={"transport": httpx.MockTransport(fake.handle)},
        ),
    )
    monkeypatch.setattr("time.sleep", lambda _seconds: None)
    accepted = {"job_id": JOB, "status": "pending", "message": "Queued"}
    fake.routes.update(
        {
            COMMIT: (202, accepted),
            REUPLOAD: (202, accepted),
            MATERIALIZE: (200, {"job_id": JOB, "status": "pending"}),
            REFRESH: (
                202,
                {
                    **accepted,
                    "run_id": RUN,
                    "dataset_id": DATASET,
                    "origin_kind": "service",
                    "trigger": "api",
                },
            ),
        }
    )
    return fake


@pytest.fixture
def commands(monkeypatch, tmp_path) -> dict[str, list[str]]:
    """Each command's arguments, with the steps before its request answered."""
    source = tmp_path / "roads.geojson"
    source.write_text("{}")
    upload = SimpleNamespace(status_code=201, parsed=SimpleNamespace(job_id=UUID(JOB)))
    preview = SimpleNamespace(
        status_code=200,
        parsed=SimpleNamespace(
            layer_name="roads",
            feature_count=1,
            crs=4326,
            geometry_type="Point",
            all_layers=None,
            schema_diff=None,
            review_reasons=[],
            review_fingerprint=None,
        ),
    )
    dataset = SimpleNamespace(
        status_code=200,
        parsed=SimpleNamespace(origin="upload", record_type="vector_dataset"),
    )
    monkeypatch.setattr("geolens_cli.publish.upload_file", lambda *a, **k: upload)
    monkeypatch.setattr("geolens_cli.replace.upload_file", lambda *a, **k: upload)
    monkeypatch.setattr("geolens_cli.replace.fetch_dataset", lambda *a: dataset)
    for endpoint in (
        "datasets.preview_file_ingest_preview_job_id_post",
        "datasets_reupload."
        "reupload_preview_datasets_dataset_id_reupload_job_id_preview_post",
    ):
        monkeypatch.setattr(
            f"geolens.api.{endpoint}.sync_detailed", lambda **_kwargs: preview
        )
    return {
        "publish": ["publish", str(source)],
        "refresh": ["refresh", DATASET],
        "replace": ["replace", DATASET, str(source), "--yes"],
        "materialize": [
            *("analysis", "materialize", DATASET),
            *("--operation", "centroid", "--title", "Centroids"),
        ],
    }


# Command -> (the request that starts its work, the ids it holds by then)
STARTS = {
    "publish": (COMMIT, [JOB]),
    "refresh": (REFRESH, [DATASET]),
    "replace": (REUPLOAD, [JOB, DATASET]),
    "materialize": (MATERIALIZE, [DATASET]),
}


def check(result, exit_code: int, ids: list[str], json_mode: bool) -> dict | None:
    assert result.exit_code == exit_code, result.output
    assert isinstance(result.exception, SystemExit)
    assert BODY not in result.output
    text = result.stdout if json_mode else result.stderr
    for known in ids:
        assert known in text
    message = json.loads(result.stdout)["error_message"] if json_mode else text
    assert "before retrying" in message
    if not json_mode:
        return None
    # The error object on stderr is there with or without the report on stdout.
    assert json.loads(result.stderr)["ok"] is False
    return json.loads(result.stdout)


@pytest.mark.parametrize("json_mode", [False, True], ids=["text", "json"])
@pytest.mark.parametrize("wait", ["--wait", "--no-wait"])
@pytest.mark.parametrize("command", STARTS)
@pytest.mark.parametrize(
    ("reply", "exit_code", "reason"),
    [
        pytest.param(lambda: html(200), EXIT_SERVER, "unreadable_reply", id="200"),
        pytest.param(lambda: html(202), EXIT_SERVER, "unreadable_reply", id="202"),
        pytest.param(lambda: html(500), EXIT_SERVER, "unreadable_reply", id="500"),
        pytest.param(lambda: html(502), EXIT_SERVER, "unreadable_reply", id="502"),
        pytest.param(lambda: html(503), EXIT_SERVER, "unreadable_reply", id="503"),
        pytest.param(lambda: html(524), EXIT_SERVER, "unreadable_reply", id="524"),
        pytest.param(
            lambda: lost(httpx.DecodingError),
            EXIT_SERVER,
            "unreadable_reply",
            id="undecodable",
        ),
        pytest.param(
            lambda: lost(httpx.ReadTimeout), EXIT_NETWORK, "network_error", id="timeout"
        ),
        pytest.param(
            lambda: lost(httpx.RemoteProtocolError),
            EXIT_NETWORK,
            "network_error",
            id="dropped",
        ),
    ],
)
def test_a_start_with_no_readable_reply_keeps_its_ids(
    runner, server, commands, command, reply, exit_code, reason, wait, json_mode
):
    route, ids = STARTS[command]
    server.routes[route] = reply()
    flags = ["--json"] if json_mode else []

    result = runner.invoke(app, [*flags, *commands[command], wait])

    report = check(result, exit_code, ids, json_mode)
    if report is not None:
        assert report["status"] == "unreadable"
        assert report["stopped_because"] == reason
    # Nothing is polled, and the request is never sent twice.
    assert len(server.seen) == 1


@pytest.mark.parametrize("json_mode", [False, True], ids=["text", "json"])
@pytest.mark.parametrize("command", STARTS)
def test_a_readable_server_error_on_a_start_keeps_its_ids(
    runner, server, commands, command, json_mode
):
    """The queue can answer 503 while a worker already owns the job."""
    route, ids = STARTS[command]
    detail = {"code": "queue_unavailable", "message": "Task queue unavailable"}
    server.routes[route] = (503, {"title": "Error", "status": 503, "detail": detail})
    flags = ["--json"] if json_mode else []

    result = runner.invoke(app, [*flags, *commands[command], "--wait"])

    report = check(result, EXIT_SERVER, ids, json_mode)
    assert "Server error (503): Task queue unavailable." in result.output
    if report is not None:
        assert report["stopped_because"] == "server_error"
        assert report["job_id"] == (JOB if JOB in ids else None)
    assert len(server.seen) == 1


def test_a_server_error_echoing_the_source_token_is_redacted(server):
    detail = "Cannot reach the source with source-secret"
    server.routes[REFRESH] = (503, {"title": "Error", "status": 503, "detail": detail})

    with pytest.raises(WorkOutcomeUnknown) as unknown:
        _refresh.start_refresh(
            make_client(INSTANCE).client, UUID(DATASET), "source-secret"
        )

    assert "source-secret" not in unknown.value.describe("The reply")
    assert "[REDACTED]" in unknown.value.describe("The reply")


def test_an_unreadable_reply_after_a_token_refresh_keeps_the_dataset_id(
    runner, server, commands, mock_keyring, monkeypatch
):
    monkeypatch.delenv("GEOLENS_TOKEN")
    _auth.replace_credentials(INSTANCE, "bearer", "old-token", no_keyring=True)
    monkeypatch.setattr(_auth, "try_refresh", lambda _instance: "new-token")
    server.routes[REFRESH] = in_turn(problem(401), html(503))

    result = runner.invoke(app, commands["refresh"])

    check(result, EXIT_SERVER, [DATASET], json_mode=False)
    assert len(server.seen) == 2


@pytest.mark.parametrize("command", STARTS)
@pytest.mark.parametrize(
    "reply", [lambda: html(401), lambda: html(404), lambda: lost(httpx.ConnectError)]
)
def test_a_start_the_server_never_took_is_an_ordinary_failure(
    runner, server, commands, command, reply
):
    server.routes[STARTS[command][0]] = reply()

    result = runner.invoke(app, commands[command])

    assert result.exit_code == EXIT_NETWORK, result.output
    assert BODY not in result.output
    assert "accepted" not in result.output


# A status read that fails after the server accepted the work
POLL_FAILURES = [
    pytest.param(lambda: html(401), EXIT_AUTH, "token_expired", id="html-401"),
    pytest.param(lambda: html(403), EXIT_AUTH, "token_expired", id="html-403"),
    pytest.param(lambda: problem(401), EXIT_AUTH, "token_expired", id="401"),
    pytest.param(lambda: problem(503), EXIT_SERVER, "poll_failed", id="503"),
    pytest.param(lambda: html(200), EXIT_SERVER, "unreadable_reply", id="html-200"),
    pytest.param(lambda: html(502), EXIT_SERVER, "unreadable_reply", id="html-502"),
    pytest.param(lambda: html(524), EXIT_SERVER, "unreadable_reply", id="html-524"),
    pytest.param(
        lambda: lost(httpx.DecodingError),
        EXIT_SERVER,
        "unreadable_reply",
        id="undecodable",
    ),
    pytest.param(
        lambda: lost(httpx.ReadError), EXIT_NETWORK, "network_error", id="dropped"
    ),
]


@pytest.mark.parametrize("json_mode", [False, True], ids=["text", "json"])
@pytest.mark.parametrize("command", ["refresh", "replace"])
@pytest.mark.parametrize(("reply", "exit_code", "reason"), POLL_FAILURES)
def test_a_failed_history_read_keeps_the_ids(
    runner, server, commands, command, reply, exit_code, reason, json_mode
):
    server.routes[RUNS] = reply()
    ids = [JOB, DATASET, RUN] if command == "refresh" else [JOB, DATASET]
    flags = ["--json"] if json_mode else []

    result = runner.invoke(app, [*flags, *commands[command], "--wait"])

    report = check(result, exit_code, ids, json_mode)
    if report is not None:
        assert report["status"] == "unreadable"
        assert report["stopped_because"] == reason


@pytest.mark.parametrize("json_mode", [False, True], ids=["text", "json"])
def test_replace_keeps_the_run_id_an_earlier_read_found(
    runner, server, commands, json_mode
):
    server.routes[RUNS] = in_turn(runs("running"), html(502))
    flags = ["--json"] if json_mode else []

    result = runner.invoke(app, [*flags, *commands["replace"], "--wait"])

    report = check(result, EXIT_SERVER, [JOB, DATASET, RUN], json_mode)
    if report is not None:
        assert report["run_id"] == RUN


def test_an_undocumented_server_error_ends_a_job_wait_with_exit_5(server):
    server.routes[JOB_STATUS] = html(502)

    poll = _refresh.wait_for_refresh(
        make_client(INSTANCE, bearer_token=server.token).client,
        UUID(JOB),
        instance=INSTANCE,
        credential_kind="bearer",
        sleep=lambda _seconds: None,
    )

    assert (poll.status, poll.exit_code) == ("unreadable", EXIT_SERVER)
    assert poll.stopped_because == "unreadable_reply"


@pytest.mark.parametrize("ends", ["asleep", "after-a-read", "during-a-read"])
def test_a_wait_that_runs_out_keeps_the_run_id_it_found(server, ends):
    now = [0.0]

    def read(_request):
        if ends == "after-a-read":
            now[0] = 11.0
        elif now[0] and ends == "during-a-read":
            now[0] = 11.0
            raise httpx.ReadTimeout("slow")
        return runs("running")

    def sleep(seconds):
        now[0] += seconds

    server.routes[RUNS] = read
    poll = _refresh.wait_for_refresh_run(
        make_client(INSTANCE, bearer_token=server.token).client,
        UUID(DATASET),
        None,
        ingest_job_id=UUID(JOB),
        instance=INSTANCE,
        credential_kind="bearer",
        interval=10.0 if ends == "asleep" else 2.0,
        timeout=10.0,
        sleep=sleep,
        monotonic=lambda: now[0],
    )

    assert poll.status == "timed_out"
    assert poll.run_id == RUN


@pytest.mark.parametrize("command", ["publish", "materialize"])
def test_a_token_that_expires_before_the_last_read_exits_3_with_the_job_id(
    runner, server, commands, command
):
    server.routes[JOB_STATUS] = in_turn(html(200), html(401))

    result = runner.invoke(app, ["--json", *commands[command]])

    assert result.exit_code == EXIT_AUTH, result.output
    report = json.loads(result.stdout)
    assert report["job_id"] == JOB
    assert report["stopped_because"] == "token_expired"


@pytest.mark.parametrize("json_mode", [False, True], ids=["text", "json"])
@pytest.mark.parametrize("command", ["publish", "materialize"])
@pytest.mark.parametrize(
    ("reply", "exit_code", "reason"),
    [
        (lambda: html(200), EXIT_SERVER, "poll_failed"),
        (lambda: html(404), EXIT_SERVER, "poll_failed"),
        (lambda: html(502), EXIT_SERVER, "poll_failed"),
        (lambda: problem(404), EXIT_GENERIC, "poll_failed"),
        (lambda: problem(503), EXIT_SERVER, "poll_failed"),
        (lambda: html(401), EXIT_AUTH, "token_expired"),
        (lambda: problem(401), EXIT_AUTH, "token_expired"),
        (lambda: lost(httpx.DecodingError), EXIT_SERVER, "poll_failed"),
        (lambda: lost(httpx.ReadError), EXIT_NETWORK, "network_error"),
        (lambda: lost(httpx.ConnectError), EXIT_NETWORK, "network_error"),
    ],
    ids=[
        *("html-200", "html-404", "html-502", "404", "503", "html-401", "401"),
        *("undecodable", "dropped", "refused"),
    ],
)
@pytest.mark.parametrize("seen", [None, "running"], ids=["first-read", "later-read"])
def test_a_failed_job_read_keeps_the_job_id(
    runner,
    server,
    commands,
    monkeypatch,
    command,
    reply,
    exit_code,
    reason,
    json_mode,
    seen,
):
    failing = reply()
    earlier = [job_status(seen)] if seen else []

    def read(request):
        if earlier:
            return earlier.pop()
        return failing(request) if callable(failing) else failing

    server.routes[JOB_STATUS] = read
    monkeypatch.setitem(
        _publish.resolve_dataset_id.__kwdefaults__, "sleep", lambda _seconds: None
    )
    flags = ["--json"] if json_mode else []

    result = runner.invoke(app, [*flags, *commands[command]])

    assert result.exit_code == exit_code, result.output
    assert BODY not in result.output
    assert "None" not in result.output
    if json_mode:
        report = json.loads(result.stdout)
        assert report["job_id"] == JOB
        assert report["dataset_id"] is None
        assert report["status"] == "unreadable"
        assert report["stopped_because"] == reason
        if callable(failing):
            assert json.loads(result.stderr)["ok"] is False
    else:
        assert JOB in result.stderr
        if reason != "token_expired":
            assert "was accepted" in result.stderr
            assert "before retrying" in result.stderr


@pytest.mark.parametrize("command", ["publish", "replace"])
def test_an_upload_answered_with_a_nonstandard_status_is_not_a_traceback(
    runner, server, commands, monkeypatch, command
):
    monkeypatch.undo()
    monkeypatch.setenv("GEOLENS_INSTANCE", INSTANCE)
    monkeypatch.setenv("GEOLENS_TOKEN", server.token)
    monkeypatch.setattr(
        geolens,
        "GeolensClient",
        functools.partial(
            geolens.GeolensClient,
            httpx_args={"transport": httpx.MockTransport(lambda _request: html(524))},
        ),
    )
    dataset = SimpleNamespace(
        status_code=200,
        parsed=SimpleNamespace(origin="upload", record_type="vector_dataset"),
    )
    monkeypatch.setattr("geolens_cli.replace.fetch_dataset", lambda *a: dataset)

    result = runner.invoke(app, commands[command])

    assert result.exit_code == EXIT_NETWORK, result.output
    assert "Server response could not be read" in result.output


# apply


MANIFEST = Path(__file__).parents[2] / "examples/manifests/url-source.yaml"
APPLY = "POST /ingest/manifest/apply"


def applied(*entries: dict) -> dict:
    return {"accepted": True, "dry_run": False, "results": list(entries)}


def entry(job: str = JOB, dataset: str | None = DATASET, key: str = "roads") -> dict:
    return {
        "dataset_key": key,
        "action": "update",
        "job_id": job,
        "dataset_id": dataset,
        "message": "Queued",
        "errors": [],
    }


def apply_wait(runner, json_mode: bool):
    flags = ["--json"] if json_mode else []
    return runner.invoke(app, [*flags, "apply", "--wait", str(MANIFEST)])


@pytest.mark.parametrize("json_mode", [False, True], ids=["text", "json"])
@pytest.mark.parametrize(("reply", "exit_code", "reason"), POLL_FAILURES)
def test_apply_reports_a_wait_error_when_history_cannot_be_read(
    runner, server, reply, exit_code, reason, json_mode
):
    server.routes[APPLY] = applied(entry())
    server.routes[RUNS] = reply()

    result = apply_wait(runner, json_mode)

    assert result.exit_code == exit_code, result.output
    assert BODY not in result.output
    assert JOB in result.stdout
    if json_mode:
        report = json.loads(result.stdout)
        assert report["ok"] is False
        assert report["failed_stage"] == "wait"
        assert report["exit_code"] == exit_code
        assert report["status"] == "unreadable"
        assert "final_status" not in report["results"][0]


@pytest.mark.parametrize("job_ended", ["failed", "complete"])
@pytest.mark.parametrize("status", [502, 504])
def test_apply_second_history_read_does_not_replace_a_failed_job(
    runner, server, status, job_ended
):
    server.routes[APPLY] = applied(entry())
    server.routes[RUNS] = in_turn({"runs": [], "total": 0}, html(status))
    server.routes[JOB_STATUS] = job_status(job_ended, error="Bad geometry")

    result = apply_wait(runner, json_mode=True)

    assert result.exit_code == EXIT_SERVER, result.output
    report = json.loads(result.stdout)
    assert report["ok"] is False
    assert report["failed_stage"] == "wait"
    [row] = report["results"]
    assert row["job_id"] == JOB
    if job_ended == "failed":
        assert row["final_status"] == "failed"
        assert row["error_message"] == "Bad geometry"
    else:
        # The run could still be held for review, so nothing says it's done.
        assert "final_status" not in row


def test_apply_wait_error_keeps_what_the_wait_learned(runner, server):
    other = "00000000-0000-0000-0000-0000000000a2"
    server.routes[APPLY] = applied(
        entry(job=other, dataset=None, key="done"), entry(key="roads")
    )
    done = {**job_status("complete", DATASET), "id": other}
    server.routes[f"GET /jobs/{other}"] = done
    server.routes[RUNS] = in_turn(runs("running"), html(502))

    result = apply_wait(runner, json_mode=True)

    assert result.exit_code == EXIT_SERVER, result.output
    first, second = json.loads(result.stdout)["results"]
    assert first["final_status"] == "complete"
    assert second["run_id"] == RUN
    assert "final_status" not in second


@pytest.mark.parametrize("json_mode", [False, True], ids=["text", "json"])
@pytest.mark.parametrize(
    ("reply", "exit_code"),
    [
        (lambda: html(200), EXIT_SERVER),
        (lambda: (200, [BODY]), EXIT_SERVER),
        (lambda: html(502), EXIT_SERVER),
        (lambda: html(524), EXIT_SERVER),
        (lambda: (503, {"other": BODY}), EXIT_SERVER),
        (lambda: html(404), EXIT_GENERIC),
        (lambda: html(401), EXIT_AUTH),
    ],
    ids=["html-200", "list-200", "html-502", "html-524", "json-503", "404", "401"],
)
def test_apply_never_prints_an_unreadable_reply(
    runner, server, reply, exit_code, json_mode
):
    server.routes[APPLY] = reply()
    flags = ["--json"] if json_mode else []

    result = runner.invoke(app, [*flags, "apply", str(MANIFEST)])

    assert result.exit_code == exit_code, result.output
    assert BODY not in result.output
    assert "could not be read" in result.output
    assert ("before retrying" in result.output) == (exit_code == EXIT_SERVER)

    dry = runner.invoke(app, [*flags, "apply", "--dry-run", str(MANIFEST)])

    assert dry.exit_code == exit_code, dry.output
    assert BODY not in dry.output
    assert "before retrying" not in dry.output


@pytest.mark.parametrize("json_mode", [False, True], ids=["text", "json"])
@pytest.mark.parametrize(
    ("error", "exit_code"),
    [
        (httpx.ReadError, EXIT_NETWORK),
        (httpx.WriteTimeout, EXIT_NETWORK),
        (httpx.DecodingError, EXIT_SERVER),
        (httpx.ConnectError, None),
    ],
)
def test_apply_says_what_a_lost_reply_may_have_done(
    runner, server, error, exit_code, json_mode
):
    server.routes[APPLY] = lost(error)
    flags = ["--json"] if json_mode else []

    result = runner.invoke(app, [*flags, "apply", str(MANIFEST)])

    assert result.exit_code == (exit_code or EXIT_NETWORK), result.output
    assert ("before retrying" in result.output) == (exit_code is not None)
    if json_mode and exit_code is not None:
        report = json.loads(result.stdout)
        assert report["status"] == "unreadable"
        assert "before retrying" in report["error"]
        assert json.loads(result.stderr)["ok"] is False

    dry = runner.invoke(app, [*flags, "apply", "--dry-run", str(MANIFEST)])

    assert dry.exit_code == EXIT_NETWORK, dry.output
    assert "before retrying" not in dry.output


def test_a_dry_run_apply_that_times_out_has_no_uncertain_status(runner, server):
    server.routes[APPLY] = lost(httpx.ReadTimeout)

    result = runner.invoke(app, ["--json", "apply", "--dry-run", str(MANIFEST)])

    assert result.exit_code == EXIT_NETWORK, result.output
    assert "status" not in json.loads(result.stdout)


@pytest.mark.parametrize("json_mode", [False, True], ids=["text", "json"])
@pytest.mark.parametrize("error", [httpx.ConnectError, httpx.ConnectTimeout])
@pytest.mark.parametrize("command", [*STARTS, "apply"])
def test_a_refused_connection_is_told_apart_from_a_lost_reply(
    runner, server, commands, command, error, json_mode
):
    """Both exit 4, but only the lost reply may have started work."""
    route = APPLY if command == "apply" else STARTS[command][0]
    args = commands.get(command) or ["apply", str(MANIFEST)]
    args = ["--json", *args] if json_mode else args

    server.routes[route] = lost(error)
    refused = runner.invoke(app, args)
    server.routes[route] = lost(httpx.ReadTimeout)
    unanswered = runner.invoke(app, args)

    assert (refused.exit_code, unanswered.exit_code) == (EXIT_NETWORK, EXIT_NETWORK)
    assert "retrying" not in refused.output
    assert "may have" not in refused.output
    assert "unreadable" not in refused.output
    if json_mode:
        assert json.loads(unanswered.stdout)["status"] == "unreadable"


# Requests the migration and user import send

ADVICE = "Look for the thing first."


def migration_commit(server, reply, uncertain):
    from geolens.api.datasets import commit_import_ingest_commit_job_id_post as commit
    from geolens.models.commit_request import CommitRequest
    from geolens_cli.arcgis_migrate_session import GeoLens
    from geolens_cli.arcgis_portal import Redactor

    server.routes[COMMIT] = reply
    session = GeoLens(make_client(INSTANCE), INSTANCE, Redactor())
    return session.call(
        commit.sync_detailed,
        job_id=UUID(JOB),
        body=CommitRequest(title="Roads"),
        expected=202,
        uncertain=uncertain,
    )


@pytest.mark.parametrize(
    ("reply", "exit_code"),
    [
        *(
            (html(status), EXIT_SERVER)
            for status in (200, 202, 500, 502, 503, 504, 524)
        ),
        (lost(httpx.DecodingError), EXIT_SERVER),
        (lost(httpx.ReadTimeout), EXIT_NETWORK),
        (lost(httpx.ReadError), EXIT_NETWORK),
    ],
)
def test_a_migration_write_with_no_readable_reply_says_what_to_check(
    server, capsys, reply, exit_code
):
    from geolens_cli.arcgis_migrate_session import OutcomeUnknown

    with pytest.raises(OutcomeUnknown) as stopped:
        migration_commit(server, reply, ADVICE)

    assert stopped.value.exit_code == exit_code
    assert f"/ingest/commit/{JOB}" in stopped.value.message
    assert stopped.value.message.endswith(ADVICE)
    assert BODY not in stopped.value.message + capsys.readouterr().err


@pytest.mark.parametrize(
    ("reply", "uncertain"),
    [
        (html(404), ADVICE),
        (lost(httpx.ConnectError), ADVICE),
        (html(503), None),
        (lost(httpx.DecodingError), None),
        (lost(httpx.ReadError), None),
    ],
)
def test_a_migration_request_that_left_nothing_behind_exits_4(server, reply, uncertain):
    import typer

    from geolens_cli.arcgis_migrate_session import OutcomeUnknown

    with pytest.raises(typer.Exit) as stopped:
        migration_commit(server, reply, uncertain)

    assert stopped.value.exit_code == EXIT_NETWORK
    assert not isinstance(stopped.value, OutcomeUnknown)


@pytest.mark.parametrize("uncertain", [ADVICE, None])
def test_a_migration_caller_still_judges_a_readable_server_error(server, uncertain):
    from geolens_cli.arcgis_migrate_session import GeoLensError

    with pytest.raises(GeoLensError) as refused:
        migration_commit(server, problem(503), uncertain)

    assert refused.value.status == 503


def test_every_migration_request_that_creates_something_says_what_to_check():
    package = Path(__file__).parents[1] / "geolens_cli"
    checked, missing = 0, []
    for path in sorted(package.glob("*.py")):
        source = path.read_text(encoding="utf-8")
        for node in ast.walk(ast.parse(source)):
            if not isinstance(node, ast.Call):
                continue
            given = {word.arg: ast.unparse(word.value) for word in node.keywords}
            name = getattr(node.func, "attr", getattr(node.func, "id", ""))
            creates = given.get("expected", "").endswith(
                ("201", "202", "COMMIT_OK_STATUS")
            )
            if name not in ("call", "_send") or not creates:
                continue
            checked += 1
            if "uncertain" not in given and "dry_run=True" not in given["body"]:
                body = ast.get_source_segment(source, node)
                missing.append(f"{path.name}:{node.lineno}: {body}")
    assert checked >= 10
    # The translation of a changed web map builds its dry-run body beforehand.
    assert [m.split(":")[0] for m in missing] == ["arcgis_migrate_webmaps.py"], missing
