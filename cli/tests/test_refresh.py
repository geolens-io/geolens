"""CLI coverage for dataset refresh dispatch, polling, and source status."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from http import HTTPStatus
from types import SimpleNamespace
from uuid import UUID

import pytest

DATASET_ID = UUID("00000000-0000-0000-0000-000000000122")
RUN_ID = UUID("00000000-0000-0000-0000-000000000123")
JOB_ID = UUID("00000000-0000-0000-0000-000000000124")
INSTANCE = "https://x.example.com/api"


def _seed_login(mock_keyring: dict) -> None:
    from geolens_cli import config

    mock_keyring[("geolens", INSTANCE)] = "cli-auth-token"
    config.write_default_instance(INSTANCE, username="alice")


def _pair_refresh_fingerprint(
    mock_keyring: dict, bearer: str, instance: str = INSTANCE
) -> None:
    """Tests that seed a bearer + refresh token
    directly into mock_keyring (bypassing store_refresh_token(), which
    would pair them automatically) must also seed the matching pairing
    fingerprint, or try_refresh() now correctly treats the refresh
    token as unpaired and discards it instead of using it."""
    from geolens_cli import auth as _auth

    mock_keyring[("geolens", f"{instance}:refresh_fp")] = _auth._fingerprint_bearer(bearer)


def _accepted(trigger: str = "api"):
    from geolens.models.dataset_refresh_response import DatasetRefreshResponse

    return SimpleNamespace(
        status_code=HTTPStatus.ACCEPTED,
        parsed=DatasetRefreshResponse(
            run_id=RUN_ID,
            job_id=JOB_ID,
            dataset_id=DATASET_ID,
            origin_kind="service",
            trigger=trigger,
            status="pending",
            message="Refresh queued from the stored source",
        ),
    )


def _problem(status: int, detail: str | dict):
    from geolens.models.problem_detail import ProblemDetail
    from geolens.models.problem_detail_detail_type_1 import ProblemDetailDetailType1

    parsed_detail = (
        ProblemDetailDetailType1.from_dict(detail)
        if isinstance(detail, dict)
        else detail
    )
    return SimpleNamespace(
        status_code=HTTPStatus(status),
        parsed=ProblemDetail(
            title="Refresh refused",
            status=status,
            detail=parsed_detail,
        ),
    )


def _patch_refresh_endpoint(monkeypatch, response, captured: dict | None = None):
    def fake_sync_detailed(**kwargs):
        if captured is not None:
            captured.update(kwargs)
        return response

    monkeypatch.setattr(
        "geolens.api.datasets_refresh."
        "refresh_dataset_datasets_dataset_id_refresh_post.sync_detailed",
        fake_sync_detailed,
    )


def _patch_run(
    monkeypatch,
    *,
    status: str,
    error_message: str | None = None,
    verification: dict | None = None,
    retention_paused: SimpleNamespace | None = None,
):
    monkeypatch.setattr(
        "geolens.api.admin.get_job_status_jobs_job_id_get.sync_detailed",
        lambda **_kwargs: SimpleNamespace(
            status_code=HTTPStatus.OK,
            parsed=SimpleNamespace(retention_paused=retention_paused),
        ),
    )
    monkeypatch.setattr(
        "geolens.api.datasets."
        "list_dataset_refresh_runs_datasets_dataset_id_refresh_runs_get.sync_detailed",
        lambda **_kwargs: SimpleNamespace(
            status_code=HTTPStatus.OK,
            parsed=SimpleNamespace(
                runs=[
                    SimpleNamespace(
                        id=RUN_ID,
                        status=status,
                        error_message=error_message,
                        verification=verification,
                    )
                ]
            ),
        ),
    )


class TestRefreshRequest:
    def test_structured_auth_file_is_sent_without_echoing_the_secret(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, tmp_path
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        captured: dict = {}
        secret = "source-password-42"
        auth_file = tmp_path / "service-auth.json"
        auth_file.write_text(
            json.dumps(
                {"method": "basic", "username": "source-user", "password": secret}
            )
        )
        _patch_refresh_endpoint(monkeypatch, _accepted(), captured)

        result = runner.invoke(
            app,
            ["--json", "refresh", str(DATASET_ID), "--auth-file", str(auth_file)],
        )

        assert result.exit_code == 0, result.output
        assert captured["body"].to_dict()["auth"] == {
            "method": "basic",
            "username": "source-user",
            "password": secret,
        }
        assert secret not in result.output

    def test_accept_blocked_run_is_sent_as_an_exact_run_id(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        captured: dict = {}
        _patch_refresh_endpoint(monkeypatch, _accepted(), captured)

        result = runner.invoke(
            app,
            [
                "--json",
                "refresh",
                str(DATASET_ID),
                "--accept-blocked-run",
                str(RUN_ID),
            ],
        )

        assert result.exit_code == 0, result.output
        assert captured["body"].to_dict() == {
            "accept_blocked_run_id": str(RUN_ID),
            "verification_policy": "standard",
        }

    def test_dispatch_exposes_the_client_created_by_reauthentication(
        self, monkeypatch
    ) -> None:
        from geolens_cli.refresh import start_refresh

        original = object()
        replacement = object()
        observed: list[object] = []

        def fake_call(_fn, **kwargs):
            kwargs["on_reauthenticated"](replacement)
            return _accepted()

        monkeypatch.setattr("geolens_cli.refresh.call_sdk_with_reauth", fake_call)

        start_refresh(
            original,
            DATASET_ID,
            instance=INSTANCE,
            credential_kind="bearer",
            credential_provenance="stored-bearer",
            on_reauthenticated=observed.append,
        )

        assert observed == [replacement]

    def test_token_and_auth_file_are_mutually_exclusive(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, tmp_path
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        called = False
        auth_file = tmp_path / "service-auth.json"
        auth_file.write_text(json.dumps({"method": "bearer", "token": "file-token"}))

        def should_not_run(**_kwargs):
            nonlocal called
            called = True

        monkeypatch.setattr(
            "geolens.api.datasets_refresh."
            "refresh_dataset_datasets_dataset_id_refresh_post.sync_detailed",
            should_not_run,
        )

        result = runner.invoke(
            app,
            [
                "refresh",
                str(DATASET_ID),
                "--token",
                "inline-token",
                "--auth-file",
                str(auth_file),
            ],
        )

        assert result.exit_code == 2
        assert "cannot be used together" in result.output
        assert called is False

    def test_no_token_omits_the_optional_body_and_preserves_202_payload(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        captured: dict = {}
        _patch_refresh_endpoint(monkeypatch, _accepted(), captured)

        result = runner.invoke(app, ["--json", "refresh", str(DATASET_ID)])

        assert result.exit_code == 0, result.output
        assert "body" not in captured
        assert set(json.loads(result.output)) == {
            "run_id",
            "job_id",
            "dataset_id",
            "origin_kind",
            "trigger",
            "status",
            "message",
        }

    def test_explicit_token_body_contains_only_token_and_is_never_printed(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        captured: dict = {}
        secret = "protected-source-token-42"
        _patch_refresh_endpoint(monkeypatch, _accepted(trigger="cli"), captured)

        result = runner.invoke(
            app,
            ["--json", "refresh", str(DATASET_ID), "--token", secret],
        )

        assert result.exit_code == 0, result.output
        assert captured["body"].to_dict() == {
            "token": secret,
            "verification_policy": "standard",
        }
        assert secret not in result.output
        assert json.loads(result.output)["trigger"] == "cli"

    def test_bare_token_option_uses_a_hidden_prompt(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        captured: dict = {}
        secret = "prompt-only-secret-84"
        _patch_refresh_endpoint(monkeypatch, _accepted(), captured)

        result = runner.invoke(
            app,
            ["refresh", str(DATASET_ID), "--token"],
            input=f"{secret}\n",
        )

        assert result.exit_code == 0, result.output
        assert "Service token:" in result.output
        assert captured["body"].to_dict() == {
            "token": secret,
            "verification_policy": "standard",
        }
        assert secret not in result.output

    def test_bare_token_can_prompt_before_wait_flag(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        captured: dict = {}
        secret = "prompt-then-wait-secret"
        _patch_refresh_endpoint(monkeypatch, _accepted(), captured)
        _patch_run(monkeypatch, status="succeeded")

        result = runner.invoke(
            app,
            ["refresh", str(DATASET_ID), "--token", "--wait"],
            input=f"{secret}\n",
        )

        assert result.exit_code == 0, result.output
        assert captured["body"].to_dict() == {
            "token": secret,
            "verification_policy": "standard",
        }
        assert secret not in result.output

    def test_an_empty_token_value_is_refused_without_a_prompt(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        captured: dict = {}
        _patch_refresh_endpoint(monkeypatch, _accepted(), captured)

        result = runner.invoke(
            app, ["--json", "refresh", str(DATASET_ID), "--token", ""]
        )

        assert result.exit_code == 2
        assert json.loads(result.output) == {
            "ok": False,
            "error": "Service token must not be empty",
        }
        assert captured == {}

    def test_a_token_flag_given_as_another_options_value_stays_that_value(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, tmp_path
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        captured: dict = {}
        _patch_refresh_endpoint(monkeypatch, _accepted(), captured)
        monkeypatch.chdir(tmp_path)
        (tmp_path / "--token").write_text(
            json.dumps({"method": "bearer", "token": "file-token"})
        )

        result = runner.invoke(
            app, ["refresh", str(DATASET_ID), "--auth-file", "--token"]
        )

        assert result.exit_code == 0, result.output
        assert "Service token:" not in result.output
        assert captured["body"].to_dict()["auth"]["token"] == "file-token"

    def test_timeout_without_wait_is_rejected_before_dispatch(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        called = False

        def should_not_run(**_kwargs):
            nonlocal called
            called = True

        monkeypatch.setattr(
            "geolens.api.datasets_refresh."
            "refresh_dataset_datasets_dataset_id_refresh_post.sync_detailed",
            should_not_run,
        )
        result = runner.invoke(
            app,
            ["refresh", str(DATASET_ID), "--timeout", "10"],
        )

        assert result.exit_code == 2
        assert "--timeout requires --wait" in result.output
        assert called is False

    def test_non_finite_wait_timeout_is_a_usage_error(
        self, runner, tmp_xdg_home, mock_keyring
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        result = runner.invoke(
            app,
            ["refresh", str(DATASET_ID), "--wait", "--timeout", "nan"],
        )

        assert result.exit_code == 2
        assert "--timeout must be a finite number greater than 0" in result.output


@pytest.mark.parametrize(
    "code,expected",
    [
        ("refresh_not_applicable", "origin does not support refresh"),
        ("origin_unavailable", "stored source binding is incomplete"),
        ("dataset_busy", "already running"),
        ("origin_changed", "source changed"),
    ],
)
def test_409_refusals_are_actionable(
    code, expected, runner, tmp_xdg_home, mock_keyring, monkeypatch
) -> None:
    from geolens_cli.main import app

    _seed_login(mock_keyring)
    _patch_refresh_endpoint(
        monkeypatch,
        _problem(409, {"code": code, "message": "backend detail"}),
    )

    result = runner.invoke(app, ["refresh", str(DATASET_ID)])

    assert result.exit_code == 1
    assert expected in result.output


def test_credential_store_unavailable_is_a_server_error(
    runner, tmp_xdg_home, mock_keyring, monkeypatch
) -> None:
    from geolens_cli.main import app

    _seed_login(mock_keyring)
    _patch_refresh_endpoint(
        monkeypatch,
        _problem(
            503,
            {
                "code": "credential_store_unavailable",
                "message": "store unavailable",
            },
        ),
    )

    result = runner.invoke(app, ["refresh", str(DATASET_ID)])

    assert result.exit_code == 5
    assert "shared credential store" in result.output


def test_ssrf_refusal_does_not_repeat_the_stored_url(
    runner, tmp_xdg_home, mock_keyring, monkeypatch
) -> None:
    from geolens_cli.main import app

    _seed_login(mock_keyring)
    rejected_url = "http://127.0.0.1/private-source"
    _patch_refresh_endpoint(
        monkeypatch,
        _problem(400, f"Stored source URL is not reachable: {rejected_url}"),
    )

    result = runner.invoke(app, ["refresh", str(DATASET_ID)])

    assert result.exit_code == 1
    assert "network-safety checks" in result.output
    assert rejected_url not in result.output


class TestRefreshWait:
    @staticmethod
    def _timeout_tracking_client():
        class Client:
            def __init__(self, timeouts: list[float] | None = None) -> None:
                self.timeouts = timeouts if timeouts is not None else []
                self.transport = SimpleNamespace(timeout=None)

            def with_timeout(self, timeout: float):
                self.timeouts.append(timeout)
                clone = Client(self.timeouts)
                clone.transport.timeout = timeout
                return clone

            def get_httpx_client(self):
                return self.transport

        return Client()

    def test_default_wait_survives_queue_time_beyond_120_seconds(
        self, monkeypatch
    ) -> None:
        """Without an explicit bound, --wait follows the job to completion.

        Queue time is unbounded, so a healthy job can still be pending or
        running after the old 120-second default without having failed.
        """
        from geolens_cli.refresh import wait_for_refresh

        elapsed = [0.0]
        statuses = iter(("pending", "running", "complete"))

        def next_status(**_kwargs):
            elapsed[0] += 61.0
            return SimpleNamespace(
                status_code=HTTPStatus.OK,
                parsed=SimpleNamespace(status=next(statuses), error_message=None),
            )

        monkeypatch.setattr(
            "geolens.api.admin.get_job_status_jobs_job_id_get.sync_detailed",
            next_status,
        )

        result = wait_for_refresh(
            SimpleNamespace(),
            JOB_ID,
            interval=0,
            sleep=lambda _seconds: None,
            monotonic=lambda: elapsed[0],
        )

        assert elapsed[0] == 183.0
        assert result.status == "complete"

    def test_explicit_timeout_still_bounds_the_poll(self, monkeypatch) -> None:
        from geolens_cli.refresh import wait_for_refresh

        elapsed = [0.0]
        client = self._timeout_tracking_client()
        statuses = iter(("pending", "running", "complete"))

        def next_status(**_kwargs):
            elapsed[0] += 61.0
            return SimpleNamespace(
                status_code=HTTPStatus.OK,
                parsed=SimpleNamespace(status=next(statuses), error_message=None),
            )

        monkeypatch.setattr(
            "geolens.api.admin.get_job_status_jobs_job_id_get.sync_detailed",
            next_status,
        )

        result = wait_for_refresh(
            client,
            JOB_ID,
            interval=0,
            timeout=120.0,
            sleep=lambda _seconds: None,
            monotonic=lambda: elapsed[0],
        )

        assert elapsed[0] == 122.0
        assert result.status == "timed_out"

    def test_timeout_stops_before_sleeping_past_deadline_or_next_get(
        self, monkeypatch
    ) -> None:
        from geolens_cli.refresh import wait_for_refresh

        elapsed = [0.0]
        requests = [0]
        request_timeouts: list[float] = []
        sleeps: list[float] = []
        client = self._timeout_tracking_client()

        def next_status(**kwargs):
            requests[0] += 1
            request_timeouts.append(kwargs["client"].get_httpx_client().timeout)
            if requests[0] == 1:
                elapsed[0] += 9.75
                status = "pending"
            else:
                status = "complete"
            return SimpleNamespace(
                status_code=HTTPStatus.OK,
                parsed=SimpleNamespace(status=status, error_message=None),
            )

        def advance_clock(seconds: float) -> None:
            sleeps.append(seconds)
            elapsed[0] += seconds

        monkeypatch.setattr(
            "geolens.api.admin.get_job_status_jobs_job_id_get.sync_detailed",
            next_status,
        )

        result = wait_for_refresh(
            client,
            JOB_ID,
            interval=1.0,
            timeout=10.0,
            sleep=advance_clock,
            monotonic=lambda: elapsed[0],
        )

        assert result.status == "timed_out"
        assert requests[0] == 1
        assert sleeps == pytest.approx([0.25])
        assert request_timeouts == pytest.approx([10.0])

    def test_each_get_reuses_transport_with_remaining_timeout_budget(
        self, monkeypatch
    ) -> None:
        from geolens_cli.refresh import wait_for_refresh

        elapsed = [0.0]
        client = self._timeout_tracking_client()
        statuses = iter(("pending", "complete"))
        request_clients = []
        request_transports = []
        request_timeouts: list[float] = []

        def next_status(**kwargs):
            request_client = kwargs["client"]
            transport = request_client.get_httpx_client()
            request_clients.append(request_client)
            request_transports.append(transport)
            request_timeouts.append(transport.timeout)
            status = next(statuses)
            if status == "pending":
                elapsed[0] += 4.0
            return SimpleNamespace(
                status_code=HTTPStatus.OK,
                parsed=SimpleNamespace(status=status, error_message=None),
            )

        monkeypatch.setattr(
            "geolens.api.admin.get_job_status_jobs_job_id_get.sync_detailed",
            next_status,
        )

        result = wait_for_refresh(
            client,
            JOB_ID,
            interval=1.0,
            timeout=10.0,
            sleep=lambda seconds: elapsed.__setitem__(0, elapsed[0] + seconds),
            monotonic=lambda: elapsed[0],
        )

        assert result.status == "complete"
        assert request_clients == [client, client]
        assert request_transports[0] is request_transports[1]
        assert request_timeouts == pytest.approx([10.0, 5.0])
        assert client.timeouts == []
        assert client.transport.timeout is None

    def test_request_timeout_at_deadline_returns_timed_out_json(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        import httpx

        from geolens_cli.main import app
        from geolens_cli.refresh import wait_for_refresh

        _seed_login(mock_keyring)
        _patch_refresh_endpoint(monkeypatch, _accepted())
        elapsed = [0.0]

        def exhaust_request_budget(**_kwargs):
            elapsed[0] = 10.0
            raise httpx.ReadTimeout("request consumed the deadline budget")

        def wait_with_clock(client, _dataset_id, _run_id, **kwargs):
            return wait_for_refresh(
                client,
                JOB_ID,
                token=kwargs["token"],
                timeout=kwargs["timeout"],
                sleep=lambda seconds: elapsed.__setitem__(0, elapsed[0] + seconds),
                monotonic=lambda: elapsed[0],
            )

        monkeypatch.setattr(
            "geolens.api.admin.get_job_status_jobs_job_id_get.sync_detailed",
            exhaust_request_budget,
        )
        monkeypatch.setattr("geolens_cli.refresh.wait_for_refresh_run", wait_with_clock)

        result = runner.invoke(
            app,
            ["--json", "refresh", str(DATASET_ID), "--wait", "--timeout", "10"],
        )

        assert result.exit_code == 1, result.output
        payload = json.loads(result.output)
        assert payload["status"] == "timed_out"
        assert "check its status later" in payload["error_message"]

    def test_request_timeout_before_deadline_is_retried_not_fatal(
        self, monkeypatch
    ) -> None:
        """A per-request timeout well before
        the operation's own deadline used to exit EXIT_NETWORK
        immediately (call_sdk's default, un-reraised behavior). It is
        now retried via poll_until() as long as the deadline hasn't
        passed — this drives the clock forward on each retry so the
        deadline IS eventually reached, then a successful read resolves
        the wait, proving the timeout alone didn't abort it."""
        import httpx

        from geolens_cli.refresh import RefreshPollResult, wait_for_refresh

        client = self._timeout_tracking_client()
        elapsed = [0.0]
        calls = {"n": 0}

        def flaky(**_kwargs):
            calls["n"] += 1
            if calls["n"] <= 2:
                raise httpx.ReadTimeout("upstream stalled before the CLI deadline")
            return SimpleNamespace(
                status_code=HTTPStatus.OK,
                parsed=SimpleNamespace(status="complete", error_message=None),
            )

        monkeypatch.setattr(
            "geolens.api.admin.get_job_status_jobs_job_id_get.sync_detailed",
            flaky,
        )

        result = wait_for_refresh(
            client,
            JOB_ID,
            timeout=100.0,
            sleep=lambda seconds: elapsed.__setitem__(0, elapsed[0] + seconds),
            monotonic=lambda: elapsed[0],
        )

        assert result == RefreshPollResult(status="complete")
        assert calls["n"] == 3

    def test_request_timeout_that_never_resolves_exits_at_the_deadline(
        self, monkeypatch
    ) -> None:
        """The counterpart to the retry case above: if EVERY request
        times out, the wait still ends once the operation's own
        deadline is reached, rather than hanging forever."""
        import httpx

        from geolens_cli.refresh import wait_for_refresh

        client = self._timeout_tracking_client()
        elapsed = [0.0]

        def always_slow(**_kwargs):
            raise httpx.ReadTimeout("upstream never responds")

        monkeypatch.setattr(
            "geolens.api.admin.get_job_status_jobs_job_id_get.sync_detailed",
            always_slow,
        )

        result = wait_for_refresh(
            client,
            JOB_ID,
            timeout=10.0,
            sleep=lambda seconds: elapsed.__setitem__(0, elapsed[0] + seconds),
            monotonic=lambda: elapsed[0],
        )

        assert result.status == "timed_out"

    def test_cli_default_wait_passes_no_deadline_to_the_poller(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        from geolens_cli.main import app
        from geolens_cli.refresh import RefreshPollResult

        _seed_login(mock_keyring)
        _patch_refresh_endpoint(monkeypatch, _accepted())
        seen: dict = {}

        def capture_wait(_client, _dataset_id, _run_id, **kwargs):
            seen.update(kwargs)
            return RefreshPollResult(status="succeeded")

        monkeypatch.setattr("geolens_cli.refresh.wait_for_refresh_run", capture_wait)

        result = runner.invoke(app, ["refresh", str(DATASET_ID), "--wait"])

        assert result.exit_code == 0, result.output
        assert seen["timeout"] is None

    def test_cli_explicit_timeout_reaches_the_poller(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        from geolens_cli.main import app
        from geolens_cli.refresh import RefreshPollResult

        _seed_login(mock_keyring)
        _patch_refresh_endpoint(monkeypatch, _accepted())
        seen: dict = {}

        def capture_wait(_client, _dataset_id, _run_id, **kwargs):
            seen.update(kwargs)
            return RefreshPollResult(status="succeeded")

        monkeypatch.setattr("geolens_cli.refresh.wait_for_refresh_run", capture_wait)

        result = runner.invoke(
            app,
            ["refresh", str(DATASET_ID), "--wait", "--timeout", "30"],
        )

        assert result.exit_code == 0, result.output
        assert seen["timeout"] == 30.0

    def test_wait_reports_the_retention_rule_an_accepted_run_paused(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        _patch_refresh_endpoint(monkeypatch, _accepted())
        _patch_run(
            monkeypatch,
            status="succeeded",
            retention_paused=SimpleNamespace(column="seen_at", days=30),
        )

        result = runner.invoke(
            app,
            ["refresh", str(DATASET_ID), "--wait", "--accept-blocked-run", str(RUN_ID)],
        )

        assert result.exit_code == 0, result.output
        assert "Row retention was paused" in result.output

    def test_wait_reads_the_job_with_a_client_signed_in_again_meanwhile(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        from geolens_cli.main import app
        from geolens_cli.refresh import RefreshPollResult

        _seed_login(mock_keyring)
        _patch_refresh_endpoint(monkeypatch, _accepted())
        replacement = object()

        def wait(*_args, on_reauthenticated=None, **_kw):
            if on_reauthenticated is not None:
                on_reauthenticated(replacement)
            return RefreshPollResult(status="succeeded", run_id=str(RUN_ID))

        read_with = []
        monkeypatch.setattr("geolens_cli.refresh.wait_for_refresh_run", wait)
        monkeypatch.setattr(
            "geolens_cli.refresh.read_retention_paused",
            lambda client, _job_id: read_with.append(client),
        )

        result = runner.invoke(app, ["refresh", str(DATASET_ID), "--wait"])

        assert result.exit_code == 0, result.output
        assert read_with == [replacement]

    @pytest.mark.parametrize(
        ("extras", "expected"),
        [
            (
                {"retention_paused": {"column": "seen_at", "days": 30}},
                {"column": "seen_at", "days": 30},
            ),
            ({"retention_paused": None}, None),
            ({}, None),
        ],
    )
    def test_reads_a_paused_rule_an_older_sdk_leaves_unparsed(
        self, monkeypatch, extras, expected
    ) -> None:
        from geolens_cli.refresh import read_retention_paused

        monkeypatch.setattr(
            "geolens.api.admin.get_job_status_jobs_job_id_get.sync_detailed",
            lambda **_kw: SimpleNamespace(
                parsed=SimpleNamespace(additional_properties=extras)
            ),
        )

        assert read_retention_paused(object(), JOB_ID) == expected

    def test_wait_reports_terminal_success(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        _patch_refresh_endpoint(monkeypatch, _accepted())
        _patch_run(monkeypatch, status="succeeded")

        result = runner.invoke(
            app,
            ["--json", "refresh", str(DATASET_ID), "--wait"],
        )

        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["status"] == "succeeded"

    @pytest.mark.parametrize("json_mode", [False, True])
    def test_wait_unreadable_history_keeps_accepted_ids(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, json_mode
    ) -> None:
        import httpx

        from geolens.api.datasets import (
            list_dataset_refresh_runs_datasets_dataset_id_refresh_runs_get as history,
        )
        from geolens_cli._sdk_helpers import EXIT_SERVER
        from geolens_cli.main import app

        real_sync_detailed = history.sync_detailed

        class _Client:
            def get_httpx_client(self):
                return httpx.Client(
                    base_url="https://x.example.com",
                    transport=httpx.MockTransport(
                        lambda request: httpx.Response(
                            200, content=b"<!DOCTYPE html><html>unreadable</html>"
                        )
                    ),
                )

        def read_history(**kwargs):
            kwargs["client"] = _Client()
            return real_sync_detailed(**kwargs)

        _seed_login(mock_keyring)
        _patch_refresh_endpoint(monkeypatch, _accepted())
        monkeypatch.setattr(history, "sync_detailed", read_history)
        args = ["--json"] if json_mode else []
        result = runner.invoke(app, [*args, "refresh", str(DATASET_ID), "--wait"])

        assert result.exit_code == EXIT_SERVER, result.output
        assert "Traceback" not in result.output
        assert "<html>" not in result.output
        if json_mode:
            payload = json.loads(result.stdout)
            assert payload["status"] == "unreadable"
            assert "before retrying" in payload["error_message"]
            assert payload["dataset_id"] == str(DATASET_ID)
            assert payload["job_id"] == str(JOB_ID)
            assert payload["run_id"] == str(RUN_ID)
        else:
            assert str(DATASET_ID) in result.output
            assert str(JOB_ID) in result.output
            assert str(RUN_ID) in result.output

    @pytest.mark.parametrize("status_code", [502, 504])
    @pytest.mark.parametrize("json_mode", [False, True])
    def test_wait_unparsed_proxy_history_keeps_accepted_ids(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, json_mode, status_code
    ) -> None:
        import httpx

        from geolens.api.datasets import (
            list_dataset_refresh_runs_datasets_dataset_id_refresh_runs_get as history,
        )
        from geolens_cli._sdk_helpers import EXIT_SERVER
        from geolens_cli.main import app

        real_sync_detailed = history.sync_detailed

        class _Client:
            raise_on_unexpected_status = False

            def get_httpx_client(self):
                return httpx.Client(
                    base_url="https://x.example.com",
                    transport=httpx.MockTransport(
                        lambda request: httpx.Response(
                            status_code,
                            content=b"<!DOCTYPE html><html>SECRET_BODY</html>",
                        )
                    ),
                )

        def read_history(**kwargs):
            kwargs["client"] = _Client()
            return real_sync_detailed(**kwargs)

        _seed_login(mock_keyring)
        _patch_refresh_endpoint(monkeypatch, _accepted())
        monkeypatch.setattr(history, "sync_detailed", read_history)
        args = ["--json"] if json_mode else []
        result = runner.invoke(app, [*args, "refresh", str(DATASET_ID), "--wait"])

        assert result.exit_code == EXIT_SERVER, result.output
        assert "Traceback" not in result.output
        assert "SECRET_BODY" not in result.output
        assert "<html>" not in result.output
        if json_mode:
            payload = json.loads(result.stdout)
            assert payload["status"] == "unreadable"
            assert "before retrying" in payload["error_message"]
            assert payload["dataset_id"] == str(DATASET_ID)
            assert payload["job_id"] == str(JOB_ID)
            assert payload["run_id"] == str(RUN_ID)
        else:
            assert str(DATASET_ID) in result.output
            assert str(JOB_ID) in result.output
            assert str(RUN_ID) in result.output
            assert "Refresh history could not be read" in result.output

    def test_wait_reports_blocked_verification(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        _patch_refresh_endpoint(monkeypatch, _accepted())
        _patch_run(
            monkeypatch,
            status="blocked",
            error_message="Review the detected changes before publication.",
            verification={
                "decision": "blocked",
                "review_reasons": ["destructive_schema_change"],
                "review_fingerprint": "review-123",
            },
        )

        result = runner.invoke(
            app,
            ["--json", "refresh", str(DATASET_ID), "--wait"],
        )

        assert result.exit_code == 6
        payload = json.loads(result.output)
        assert payload["status"] == "blocked"
        assert payload["verification"]["review_reasons"] == [
            "destructive_schema_change"
        ]

    def test_human_blocked_output_names_the_reasons_and_the_accept_command(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        _patch_refresh_endpoint(monkeypatch, _accepted())
        _patch_run(
            monkeypatch,
            status="blocked",
            verification={"review_reasons": ["srid_changed"]},
        )

        result = runner.invoke(app, ["refresh", str(DATASET_ID), "--wait"])

        assert result.exit_code == 6, result.output
        assert "coordinate reference system" in result.output
        assert (
            f"Accept with: geolens refresh {DATASET_ID} --accept-blocked-run {RUN_ID}"
            in result.output
        )

    def test_run_poll_keeps_the_reauthenticated_client(self, monkeypatch) -> None:
        from geolens_cli.refresh import wait_for_refresh_run

        original = object()
        replacement = object()
        clients: list[object] = []

        def fake_call(_fn, **kwargs):
            clients.append(kwargs["client"])
            if len(clients) == 1:
                kwargs["on_reauthenticated"](replacement)
                status = "running"
            else:
                status = "succeeded"
            return SimpleNamespace(
                status_code=HTTPStatus.OK,
                parsed=SimpleNamespace(
                    runs=[
                        SimpleNamespace(
                            id=RUN_ID,
                            status=status,
                            error_message=None,
                            verification=None,
                        )
                    ]
                ),
            )

        monkeypatch.setattr("geolens_cli.refresh.call_sdk_with_reauth", fake_call)

        result = wait_for_refresh_run(
            original,
            DATASET_ID,
            RUN_ID,
            instance=INSTANCE,
            credential_kind="bearer",
            credential_provenance="stored-bearer",
            interval=0,
            sleep=lambda _seconds: None,
        )

        assert result.status == "succeeded"
        assert clients == [original, replacement]

    def test_run_poll_clamps_request_and_sleep_to_the_deadline(
        self, monkeypatch
    ) -> None:
        from geolens_cli.refresh import wait_for_refresh_run

        elapsed = [0.0]
        sleeps: list[float] = []
        request_timeouts: list[float] = []
        client = self._timeout_tracking_client()

        def fake_call(_fn, **kwargs):
            request_timeouts.append(kwargs["client"].get_httpx_client().timeout)
            elapsed[0] += 9.75
            return SimpleNamespace(
                status_code=HTTPStatus.OK,
                parsed=SimpleNamespace(
                    runs=[
                        SimpleNamespace(
                            id=RUN_ID,
                            status="running",
                            error_message=None,
                            verification=None,
                        )
                    ]
                ),
            )

        def advance_clock(seconds: float) -> None:
            sleeps.append(seconds)
            elapsed[0] += seconds

        monkeypatch.setattr("geolens_cli.refresh.call_sdk_with_reauth", fake_call)

        result = wait_for_refresh_run(
            client,
            DATASET_ID,
            RUN_ID,
            instance=INSTANCE,
            credential_kind="bearer",
            timeout=10.0,
            interval=1.0,
            sleep=advance_clock,
            monotonic=lambda: elapsed[0],
        )

        assert result.status == "timed_out"
        assert request_timeouts == pytest.approx([10.0])
        assert sleeps == pytest.approx([0.25])
        assert client.transport.timeout is None

    def test_failed_job_is_nonzero_and_redacts_the_submitted_token(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        secret = "never-print-this-service-token"
        _patch_refresh_endpoint(monkeypatch, _accepted())
        _patch_run(
            monkeypatch,
            status="failed",
            error_message=f"Upstream rejected credential {secret}",
        )

        result = runner.invoke(
            app,
            ["refresh", str(DATASET_ID), "--token", secret, "--wait"],
        )

        assert result.exit_code == 1
        assert secret not in result.output
        assert "[REDACTED]" in result.output


class TestDatasetStatus:
    @staticmethod
    def _dataset():
        return SimpleNamespace(
            id=DATASET_ID,
            title="Parcels",
            record_status="published",
            origin="service",
            source_freshness="overdue",
            source_health="inaccessible",
            source_health_detail="unauthorized",
            last_refreshed_at=datetime(2026, 8, 1, 12, 0, tzinfo=UTC),
            last_checked_at=datetime(2026, 8, 8, 12, 0, tzinfo=UTC),
            update_frequency="daily",
        )

    def _patch_status(self, monkeypatch) -> None:
        monkeypatch.setattr(
            "geolens.api.datasets."
            "get_single_dataset_datasets_dataset_id_get.sync_detailed",
            lambda **_kwargs: SimpleNamespace(
                status_code=HTTPStatus.OK,
                parsed=self._dataset(),
            ),
        )

    def test_human_status_shows_origin_freshness_and_health(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        self._patch_status(monkeypatch)

        result = runner.invoke(app, ["status", str(DATASET_ID)])

        assert result.exit_code == 0, result.output
        for value in ("service", "overdue", "inaccessible", "unauthorized"):
            assert value in result.output

    def test_quiet_status_suppresses_the_human_table(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        self._patch_status(monkeypatch)

        result = runner.invoke(app, ["--quiet", "status", str(DATASET_ID)])

        assert result.exit_code == 0, result.output
        assert result.output == ""

    def test_json_status_uses_the_shipped_dataset_fields(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        from geolens_cli.main import app

        _seed_login(mock_keyring)
        self._patch_status(monkeypatch)

        result = runner.invoke(
            app,
            ["--quiet", "--json", "status", str(DATASET_ID)],
        )

        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert payload["origin"] == "service"
        assert payload["source_freshness"] == "overdue"
        assert payload["source_health"] == "inaccessible"
        assert payload["source_health_detail"] == "unauthorized"


class TestDatasetStatusRefreshRetry:
    """`geolens status` spends a stored refresh token on a
    401 instead of hard-failing, even when the access token has expired
    and login stored a refresh token that can renew it."""

    def test_expired_token_is_refreshed_and_the_retry_succeeds(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        from geolens_cli import config as _config
        from geolens_cli.main import app

        mock_keyring[("geolens", INSTANCE)] = "expired-access-token"
        mock_keyring[("geolens", f"{INSTANCE}:refresh")] = "valid-refresh-token"
        _pair_refresh_fingerprint(mock_keyring, "expired-access-token")
        _config.write_default_instance(INSTANCE, username="alice")

        calls = {"status": 0}

        def status_endpoint(**kwargs):
            calls["status"] += 1
            if calls["status"] == 1:
                return SimpleNamespace(status_code=HTTPStatus.UNAUTHORIZED, parsed=None)
            return SimpleNamespace(
                status_code=HTTPStatus.OK,
                parsed=TestDatasetStatus._dataset(),
            )

        monkeypatch.setattr(
            "geolens.api.datasets."
            "get_single_dataset_datasets_dataset_id_get.sync_detailed",
            status_endpoint,
        )
        monkeypatch.setattr(
            "geolens.api.auth.refresh_auth_refresh_post.sync_detailed",
            lambda **kwargs: SimpleNamespace(
                status_code=HTTPStatus.OK,
                parsed=SimpleNamespace(
                    access_token="rotated-access-token",
                    refresh_token=None,
                ),
            ),
        )

        result = runner.invoke(app, ["status", str(DATASET_ID)])

        assert result.exit_code == 0, result.output
        assert calls["status"] == 2
        assert mock_keyring[("geolens", INSTANCE)] == "rotated-access-token"

    def test_refresh_failure_still_exits_auth(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        from geolens_cli import config as _config
        from geolens_cli._sdk_helpers import EXIT_AUTH
        from geolens_cli.main import app

        mock_keyring[("geolens", INSTANCE)] = "expired-access-token"
        mock_keyring[("geolens", f"{INSTANCE}:refresh")] = "stale-refresh-token"
        _config.write_default_instance(INSTANCE, username="alice")

        monkeypatch.setattr(
            "geolens.api.datasets."
            "get_single_dataset_datasets_dataset_id_get.sync_detailed",
            lambda **kwargs: SimpleNamespace(
                status_code=HTTPStatus.UNAUTHORIZED, parsed=None
            ),
        )
        monkeypatch.setattr(
            "geolens.api.auth.refresh_auth_refresh_post.sync_detailed",
            lambda **kwargs: SimpleNamespace(status_code=HTTPStatus.UNAUTHORIZED, parsed=None),
        )

        result = runner.invoke(app, ["status", str(DATASET_ID)])

        assert result.exit_code == EXIT_AUTH, result.output


class TestReauthReviewRoundOne:
    """Three follow-ups on
    call_sdk_with_reauth found on the initial review."""

    def test_403_never_triggers_a_refresh(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        """A 403 is a real permission denial, not an expired token. Treating
        it like a 401 let a legacy profile holding both an API key and a
        stale refresh token silently retry as a different (renewed-bearer)
        identity instead of surfacing the denial."""
        from geolens_cli import config as _config
        from geolens_cli._sdk_helpers import EXIT_AUTH
        from geolens_cli.main import app

        mock_keyring[("geolens", INSTANCE)] = "current-api-key-holder-token"
        mock_keyring[("geolens", f"{INSTANCE}:refresh")] = "some-refresh-token"
        _config.write_default_instance(INSTANCE, username="alice")

        monkeypatch.setattr(
            "geolens.api.datasets."
            "get_single_dataset_datasets_dataset_id_get.sync_detailed",
            lambda **kwargs: SimpleNamespace(
                status_code=HTTPStatus.FORBIDDEN, parsed=None
            ),
        )

        refresh_calls = {"count": 0}

        def refresh_endpoint(**kwargs):
            refresh_calls["count"] += 1
            return SimpleNamespace(
                status_code=HTTPStatus.OK,
                parsed=SimpleNamespace(
                    access_token="should-never-be-issued", refresh_token=None
                ),
            )

        monkeypatch.setattr(
            "geolens.api.auth.refresh_auth_refresh_post.sync_detailed",
            refresh_endpoint,
        )

        result = runner.invoke(app, ["status", str(DATASET_ID)])

        assert result.exit_code == EXIT_AUTH, result.output
        assert refresh_calls["count"] == 0, "try_refresh must not run on a 403"

    def test_refresh_request_is_bounded(
        self, tmp_xdg_home, mock_keyring
    ) -> None:
        """try_refresh() used to build its client with the SDK's default
        timeout=None (unbounded), so a stalled refresh endpoint hung the
        calling command forever. The request must carry a finite bound —
        simulated here by a refresh endpoint that raises TimeoutException,
        which try_refresh must absorb into a clean None rather than
        propagating or hanging."""
        import httpx

        from geolens_cli import auth as _auth
        from geolens_cli._sdk_helpers import DEFAULT_HTTP_TIMEOUT_SECONDS

        _auth.store_bearer_token(INSTANCE, "current-bearer")
        _auth.store_refresh_token(
            INSTANCE, "some-refresh-token", bearer_token="current-bearer"
        )

        seen_timeout = None

        def stalled_refresh(**kwargs):
            nonlocal seen_timeout
            seen_timeout = kwargs["client"].get_httpx_client().timeout
            raise httpx.TimeoutException("refresh endpoint never responded")

        import unittest.mock

        with unittest.mock.patch(
            "geolens.api.auth.refresh_auth_refresh_post.sync_detailed",
            stalled_refresh,
        ):
            result = _auth.try_refresh(INSTANCE)

        assert result is None
        assert seen_timeout is not None
        assert seen_timeout == httpx.Timeout(DEFAULT_HTTP_TIMEOUT_SECONDS)

    def test_env_token_401_is_never_refreshed_from_a_stored_session(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        """This test used to pin the OPPOSITE
        of what it now asserts -- rebuild_client() re-resolved
        credentials from scratch, and a higher-precedence GEOLENS_TOKEN
        env var outranked a stored credential, so with an expired
        env token and a valid stored refresh token, the retry kept
        resending the SAME expired env token and burned the rotated
        refresh token for nothing. The first fix "fixed" this by making the
        retry carry the token try_refresh() just returned instead of
        re-resolving -- but that meant an expired GEOLENS_TOKEN silently
        spent a stored login's refresh token and continued the command
        as THAT stored principal, never telling the operator their env
        override was rejected. credential_provenance now narrows
        the refresh attempt to a STORED bearer session only. An env
        token's 401 is now reported directly, naming GEOLENS_TOKEN, and
        the stored refresh token underneath it is never touched.

        Pin (P2): env token + 401 + a stored refresh token
        present -> no refresh call, error names GEOLENS_TOKEN, keyring
        (the refresh token entry) untouched."""
        from geolens_cli import config as _config
        from geolens_cli._sdk_helpers import EXIT_AUTH
        from geolens_cli.main import app

        monkeypatch.setenv("GEOLENS_TOKEN", "expired-env-token")
        mock_keyring[("geolens", f"{INSTANCE}:refresh")] = "valid-refresh-token"
        _config.write_default_instance(INSTANCE, username="alice")

        seen_tokens: list[str] = []
        refresh_calls = {"count": 0}

        def status_endpoint(**kwargs):
            seen_tokens.append(kwargs["client"].token)
            return SimpleNamespace(status_code=HTTPStatus.UNAUTHORIZED, parsed=None)

        def refresh_endpoint(**kwargs):
            refresh_calls["count"] += 1
            return SimpleNamespace(
                status_code=HTTPStatus.OK,
                parsed=SimpleNamespace(
                    access_token="rotated-access-token",
                    refresh_token=None,
                ),
            )

        monkeypatch.setattr(
            "geolens.api.datasets."
            "get_single_dataset_datasets_dataset_id_get.sync_detailed",
            status_endpoint,
        )
        monkeypatch.setattr(
            "geolens.api.auth.refresh_auth_refresh_post.sync_detailed",
            refresh_endpoint,
        )

        result = runner.invoke(app, ["status", str(DATASET_ID)])

        assert result.exit_code == EXIT_AUTH, result.output
        assert "GEOLENS_TOKEN" in result.output
        # Exactly one request -- with the original expired env token --
        # was ever sent; no retry, so no second (rotated) token to see.
        assert seen_tokens == ["expired-env-token"]
        assert refresh_calls["count"] == 0, "the refresh endpoint must never be called"
        assert mock_keyring[("geolens", f"{INSTANCE}:refresh")] == "valid-refresh-token", (
            "the stored refresh token must be untouched"
        )


class TestWhoamiEnvTokenNeverRefreshes:
    """Whoami shares call_sdk_with_reauth
    with status -- the same env-token-must-never-refresh rule applies
    there too, exercised through the actual whoami command rather than
    a direct call_sdk_with_reauth unit test."""

    def test_whoami_reports_the_env_token_rejection_without_refreshing(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        """Pin: env token + 401 + a stored refresh token present ->
        whoami refuses naming GEOLENS_TOKEN, no refresh call, the
        stored refresh token is untouched."""
        from unittest.mock import MagicMock

        import geolens
        import geolens.api.auth.me_auth_me_get as _me_mod
        from geolens_cli._sdk_helpers import EXIT_AUTH
        from geolens_cli.main import app

        monkeypatch.setenv("GEOLENS_TOKEN", "expired-env-token")
        mock_keyring[("geolens", f"{INSTANCE}:refresh")] = "valid-refresh-token"

        monkeypatch.setattr(geolens, "GeolensClient", MagicMock())
        monkeypatch.setattr(
            _me_mod,
            "sync_detailed",
            MagicMock(return_value=SimpleNamespace(status_code=401, parsed=None)),
        )
        refresh_calls = {"count": 0}

        def refresh_endpoint(**kwargs):
            refresh_calls["count"] += 1
            return SimpleNamespace(
                status_code=HTTPStatus.OK,
                parsed=SimpleNamespace(
                    access_token="rotated-access-token", refresh_token=None
                ),
            )

        monkeypatch.setattr(
            "geolens.api.auth.refresh_auth_refresh_post.sync_detailed",
            refresh_endpoint,
        )

        result = runner.invoke(app, ["--instance", INSTANCE, "whoami"])

        assert result.exit_code == EXIT_AUTH, result.output
        assert "GEOLENS_TOKEN" in result.output
        assert refresh_calls["count"] == 0, "the refresh endpoint must never be called"
        assert mock_keyring[("geolens", f"{INSTANCE}:refresh")] == "valid-refresh-token"


class TestReauthReviewRoundThree:
    """Refresh must only be attempted
    for a client authenticated with a bearer token."""

    def test_api_key_client_with_a_stored_refresh_token_never_refreshes_on_401(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        """A revoked or mistyped API key gets 401 from _resolve_api_key()
        returning None (not 403 — the backend treats it the same as no
        credential at all). A legacy profile can hold both an API key
        AND an old refresh token; refreshing that unrelated bearer
        session and retrying with it would silently switch identity
        instead of reporting the invalid key."""
        from geolens_cli import config as _config
        from geolens_cli._sdk_helpers import EXIT_AUTH
        from geolens_cli.main import app

        monkeypatch.delenv("GEOLENS_TOKEN", raising=False)
        mock_keyring[("geolens", f"{INSTANCE}:api_key")] = "revoked-or-mistyped-key"
        mock_keyring[("geolens", f"{INSTANCE}:refresh")] = "unrelated-stored-refresh-token"
        _config.write_default_instance(INSTANCE, username=None)

        monkeypatch.setattr(
            "geolens.api.datasets."
            "get_single_dataset_datasets_dataset_id_get.sync_detailed",
            lambda **kwargs: SimpleNamespace(
                status_code=HTTPStatus.UNAUTHORIZED, parsed=None
            ),
        )

        refresh_calls = {"count": 0}

        def refresh_endpoint(**kwargs):
            refresh_calls["count"] += 1
            return SimpleNamespace(
                status_code=HTTPStatus.OK,
                parsed=SimpleNamespace(
                    access_token="should-never-be-issued", refresh_token=None
                ),
            )

        monkeypatch.setattr(
            "geolens.api.auth.refresh_auth_refresh_post.sync_detailed",
            refresh_endpoint,
        )

        result = runner.invoke(app, ["status", str(DATASET_ID)])

        assert result.exit_code == EXIT_AUTH, result.output
        assert refresh_calls["count"] == 0, (
            "try_refresh must not run for an API-key client, even with a "
            "stored refresh token present"
        )

    def test_anonymous_client_never_refreshes_on_401(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        """No credential at all is the same story: no bearer session to
        refresh, so nothing should be attempted."""
        from geolens_cli import config as _config
        from geolens_cli._sdk_helpers import EXIT_AUTH
        from geolens_cli.main import app

        monkeypatch.delenv("GEOLENS_TOKEN", raising=False)
        mock_keyring[("geolens", f"{INSTANCE}:refresh")] = "unrelated-stored-refresh-token"
        _config.write_default_instance(INSTANCE, username=None)

        monkeypatch.setattr(
            "geolens.api.datasets."
            "get_single_dataset_datasets_dataset_id_get.sync_detailed",
            lambda **kwargs: SimpleNamespace(
                status_code=HTTPStatus.UNAUTHORIZED, parsed=None
            ),
        )

        refresh_calls = {"count": 0}

        def refresh_endpoint(**kwargs):
            refresh_calls["count"] += 1
            return SimpleNamespace(
                status_code=HTTPStatus.OK,
                parsed=SimpleNamespace(
                    access_token="should-never-be-issued", refresh_token=None
                ),
            )

        monkeypatch.setattr(
            "geolens.api.auth.refresh_auth_refresh_post.sync_detailed",
            refresh_endpoint,
        )

        result = runner.invoke(app, ["status", str(DATASET_ID)])

        assert result.exit_code == EXIT_AUTH, result.output
        assert refresh_calls["count"] == 0

    def test_bearer_client_still_refreshes_on_401(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        """Sanity check the gate doesn't over-fire: a genuine bearer
        client must still refresh-retry (unchanged behavior)."""
        from geolens_cli import config as _config
        from geolens_cli.main import app

        monkeypatch.delenv("GEOLENS_TOKEN", raising=False)
        mock_keyring[("geolens", INSTANCE)] = "expired-access-token"
        mock_keyring[("geolens", f"{INSTANCE}:refresh")] = "valid-refresh-token"
        _pair_refresh_fingerprint(mock_keyring, "expired-access-token")
        _config.write_default_instance(INSTANCE, username="alice")

        calls = {"status": 0}

        def status_endpoint(**kwargs):
            calls["status"] += 1
            if calls["status"] == 1:
                return SimpleNamespace(status_code=HTTPStatus.UNAUTHORIZED, parsed=None)
            return SimpleNamespace(
                status_code=HTTPStatus.OK,
                parsed=TestDatasetStatus._dataset(),
            )

        monkeypatch.setattr(
            "geolens.api.datasets."
            "get_single_dataset_datasets_dataset_id_get.sync_detailed",
            status_endpoint,
        )
        monkeypatch.setattr(
            "geolens.api.auth.refresh_auth_refresh_post.sync_detailed",
            lambda **kwargs: SimpleNamespace(
                status_code=HTTPStatus.OK,
                parsed=SimpleNamespace(
                    access_token="rotated-access-token", refresh_token=None
                ),
            ),
        )

        result = runner.invoke(app, ["status", str(DATASET_ID)])

        assert result.exit_code == 0, result.output
        assert calls["status"] == 2


class TestRefreshPersistenceFailureNeverCrashes:
    """try_refresh()'s optional-return contract
    ("None on failure, never raise") covered the HTTP call and response
    parsing, but not the actual PERSISTENCE of a successful rotation --
    store_bearer_token()/store_refresh_token() propagate uncaught when
    a sink genuinely cannot be written (keyring locked AND the
    credentials.toml fallback also fails). The only caller
    (_sdk_helpers.call_sdk_with_reauth) does not catch storage
    exceptions, so a command already deep in its own request handling
    died with an unrelated traceback -- AFTER the server had already
    rotated the refresh token server-side, which is worse than an
    ordinary failed refresh: the old refresh token is now invalid too.

    Parametrized over every persistence sink named in the finding
    (bearer write, refresh-token write, an unwritable credentials.toml
    specifically) x both callers of try_refresh() through
    call_sdk_with_reauth (whoami, status). manifest apply's own retry
    path was also audited: it never calls call_sdk_with_reauth (plain
    call_sdk only, no reauth), so there is nothing to parametrize
    there."""

    def _break_bearer_sink(self, monkeypatch, mock_keyring) -> None:
        """The original session is keyring-backed; both the keyring
        write and the file fallback fail for the bearer account --
        store_bearer_token() has nowhere left to land the new access
        token."""
        from geolens_cli import auth as _auth
        from keyring.errors import KeyringError

        mock_keyring[("geolens", INSTANCE)] = "expired-access-token"
        mock_keyring[("geolens", f"{INSTANCE}:refresh")] = "valid-refresh-token"
        _pair_refresh_fingerprint(mock_keyring, "expired-access-token")

        monkeypatch.setattr(
            "keyring.set_password",
            lambda *a, **k: (_ for _ in ()).throw(KeyringError("keyring locked")),
        )
        monkeypatch.setattr(
            _auth,
            "_write_credentials_file",
            lambda *a, **k: (_ for _ in ()).throw(OSError("read-only file system")),
        )

    def _break_refresh_sink(self, monkeypatch, mock_keyring) -> None:
        """The original session is keyring-backed; the bearer write
        succeeds (keyring is fine for that account), but the refresh-
        token write's OWN keyring account is separately broken and the
        file fallback also fails."""
        from geolens_cli import auth as _auth
        from keyring.errors import KeyringError

        mock_keyring[("geolens", INSTANCE)] = "expired-access-token"
        mock_keyring[("geolens", f"{INSTANCE}:refresh")] = "valid-refresh-token"
        _pair_refresh_fingerprint(mock_keyring, "expired-access-token")

        real_set_password = __import__("keyring").set_password

        def flaky_set_password(service, account, value):
            if account.endswith(":refresh"):
                raise KeyringError("keyring locked for this account")
            return real_set_password(service, account, value)

        monkeypatch.setattr("keyring.set_password", flaky_set_password)
        monkeypatch.setattr(
            _auth,
            "_write_credentials_file",
            lambda *a, **k: (_ for _ in ()).throw(OSError("read-only file system")),
        )

    def _break_credentials_file_sink(self, monkeypatch, mock_keyring) -> None:
        """The ORIGINAL session is FILE-backed (--no-keyring login, or
        an unavailable keyring at the time), per _detect_credential_
        backend, so no_keyring=True forces both writes straight to
        credentials.toml with no keyring leg to fall back to -- and
        the file itself has since become unwritable."""
        from geolens_cli import auth as _auth

        _auth.store_bearer_token(INSTANCE, "expired-access-token", no_keyring=True)
        _auth.store_refresh_token(
            INSTANCE,
            "valid-refresh-token",
            bearer_token="expired-access-token",
            no_keyring=True,
        )

        monkeypatch.setattr(
            _auth,
            "_write_credentials_file",
            lambda *a, **k: (_ for _ in ()).throw(OSError("read-only file system")),
        )

    _SINKS = {
        "bearer_keyring_and_file_fail": _break_bearer_sink,
        "refresh_keyring_and_file_fail": _break_refresh_sink,
        "credentials_file_unwritable": _break_credentials_file_sink,
    }

    def _setup_refresh_endpoint(self, monkeypatch) -> dict:
        calls = {"count": 0}

        def refresh_endpoint(**kwargs):
            calls["count"] += 1
            return SimpleNamespace(
                status_code=HTTPStatus.OK,
                parsed=SimpleNamespace(
                    access_token="rotated-access-token",
                    refresh_token="rotated-refresh-token",
                ),
            )

        monkeypatch.setattr(
            "geolens.api.auth.refresh_auth_refresh_post.sync_detailed",
            refresh_endpoint,
        )
        return calls

    @pytest.mark.parametrize("sink", sorted(_SINKS))
    @pytest.mark.parametrize("caller", ["whoami", "status"])
    def test_a_storage_failure_after_a_successful_rotation_never_crashes(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, sink: str, caller: str
    ) -> None:
        from geolens_cli import auth as _auth
        from geolens_cli import config as _config
        from geolens_cli._sdk_helpers import EXIT_AUTH
        from geolens_cli.main import app

        monkeypatch.delenv("GEOLENS_TOKEN", raising=False)
        _config.write_default_instance(INSTANCE, username="alice")

        self._SINKS[sink](self, monkeypatch, mock_keyring)
        refresh_calls = self._setup_refresh_endpoint(monkeypatch)

        warnings: list[str] = []
        original_warning = _auth.log.warning

        def spying_warning(message, *args, **kwargs):
            warnings.append(message)
            return original_warning(message, *args, **kwargs)

        monkeypatch.setattr(_auth.log, "warning", spying_warning)

        if caller == "whoami":
            import geolens
            import geolens.api.auth.me_auth_me_get as _me_mod
            from unittest.mock import MagicMock

            monkeypatch.setattr(geolens, "GeolensClient", MagicMock())
            monkeypatch.setattr(
                _me_mod,
                "sync_detailed",
                MagicMock(
                    return_value=SimpleNamespace(status_code=HTTPStatus.UNAUTHORIZED, parsed=None)
                ),
            )
            result = runner.invoke(app, ["--instance", INSTANCE, "whoami"])
        else:
            monkeypatch.setattr(
                "geolens.api.datasets."
                "get_single_dataset_datasets_dataset_id_get.sync_detailed",
                lambda **kwargs: SimpleNamespace(
                    status_code=HTTPStatus.UNAUTHORIZED, parsed=None
                ),
            )
            result = runner.invoke(app, ["status", str(DATASET_ID)])

        # No traceback: typer/click only ever produces a clean exit
        # this way when nothing propagated out uncaught.
        assert result.exception is None or isinstance(result.exception, SystemExit), (
            f"an exception escaped: {result.exception!r}"
        )
        assert result.exit_code == EXIT_AUTH, result.output
        # The refresh endpoint really was called (the rotation this
        # test is about genuinely happened server-side) -- the bug this
        # closes is specifically about what happens AFTER that succeeds.
        assert refresh_calls["count"] == 1
        # Exactly one warning explaining the situation, not a crash.
        assert (
            sum(
                warning.startswith("refresh_rotated_but_not_stored")
                for warning in warnings
            )
            == 1
        )


def _setup_bearer_provenance(mock_keyring: dict, monkeypatch, provenance: str) -> str:
    """Store a bearer credential per `provenance` and return its value
    (the value try_refresh() must PROVE a refresh token is paired
    with). "interactive" and "manual" are both keyring-stored bearers
    -- they produce the IDENTICAL credential_provenance == "stored-
    bearer" tag (it does not distinguish HOW a stored bearer got
    there, only THAT it's stored vs. env) -- given distinct literal
    values purely so each row's setup and assertions read clearly."""
    if provenance == "env":
        monkeypatch.setenv("GEOLENS_TOKEN", "env-bearer-token")
        return "env-bearer-token"
    monkeypatch.delenv("GEOLENS_TOKEN", raising=False)
    bearer = "interactive-bearer-token" if provenance == "interactive" else "manual-bearer-token"
    mock_keyring[("geolens", INSTANCE)] = bearer
    return bearer


def _setup_refresh_state(mock_keyring: dict, current_bearer: str, refresh_state: str) -> None:
    """Construct the refresh-token/fingerprint state named by
    `refresh_state`, relative to `current_bearer` (the bearer this
    test row just stored)."""
    from geolens_cli import auth as _auth

    if refresh_state == "absent":
        return
    mock_keyring[("geolens", f"{INSTANCE}:refresh")] = "some-refresh-token"
    if refresh_state == "paired":
        mock_keyring[("geolens", f"{INSTANCE}:refresh_fp")] = _auth._fingerprint_bearer(
            current_bearer
        )
    elif refresh_state == "unpaired-legacy":
        pass  # No fingerprint field at all -- a legacy profile.
    elif refresh_state == "mismatched":
        mock_keyring[("geolens", f"{INSTANCE}:refresh_fp")] = _auth._fingerprint_bearer(
            "some-other-stale-bearer"
        )
    else:
        raise AssertionError(f"unhandled refresh_state: {refresh_state!r}")


# The refresh-pairing dimension of the credential-
# resolution matrix. Keys are (bearer_provenance, refresh_state); the
# value is whether try_refresh() may spend the refresh token (True) or
# must discard it and report the normal auth error with NO refresh
# call made (False).
#
# "interactive" and "manual" both resolve to credential_provenance ==
# "stored-bearer" (the tag does not track HOW a stored bearer got
# there) -- the pairing mechanism is intentionally NOT a
# provenance flag, only a fingerprint proving "this refresh token
# belongs to the CURRENTLY stored bearer." (manual, paired) is
# therefore a SYNTHETIC row: a real `login --token`/`--api-key` never
# calls store_refresh_token() at all (the server does not issue a
# refresh token for a manually-supplied credential), so this exact
# state cannot arise from ordinary command usage -- it is included to
# prove the mechanism is purely state-based, not provenance-based, and
# it legitimately succeeds under that mechanism. (manual, unpaired-
# legacy) and (manual, mismatched) ARE the realistic finding scenario:
# a stale refresh token an earlier interactive login left behind,
# surviving a later `login --token`/`--api-key` that never cleared it.
# "env" never reaches try_refresh() at all (it gates on
# credential_provenance == "stored-bearer" before ever consulting a
# refresh token), so every env row is False regardless of refresh_state.
REFRESH_MATRIX = {
    ("interactive", "absent"): False,
    ("interactive", "paired"): True,
    ("interactive", "unpaired-legacy"): False,
    ("interactive", "mismatched"): False,
    ("manual", "absent"): False,
    ("manual", "paired"): True,
    ("manual", "unpaired-legacy"): False,
    ("manual", "mismatched"): False,
    ("env", "absent"): False,
    ("env", "paired"): False,
    ("env", "unpaired-legacy"): False,
    ("env", "mismatched"): False,
}


class TestRefreshPairingMatrix:
    """The class-closing test for the refresh-
    pairing dimension, extending the credential-resolution
    matrix. 12 rows: refresh in {absent, paired, unpaired-legacy,
    mismatched} x bearer provenance {interactive, manual, env}. Only
    a stored bearer with a correctly PAIRED refresh token may refresh;
    every other row ends in the normal auth error (EXIT_AUTH) with the
    refresh endpoint never called."""

    @pytest.mark.parametrize(
        "provenance,refresh_state", sorted(REFRESH_MATRIX), ids=lambda v: str(v)
    )
    def test_refresh_pairing_row(
        self,
        runner,
        tmp_xdg_home,
        mock_keyring,
        monkeypatch,
        provenance: str,
        refresh_state: str,
    ) -> None:
        from geolens_cli import config as _config
        from geolens_cli._sdk_helpers import EXIT_AUTH
        from geolens_cli.main import app

        current_bearer = _setup_bearer_provenance(mock_keyring, monkeypatch, provenance)
        _setup_refresh_state(mock_keyring, current_bearer, refresh_state)
        _config.write_default_instance(INSTANCE, username="alice")

        refresh_calls = {"count": 0}

        def refresh_endpoint(**kwargs):
            refresh_calls["count"] += 1
            return SimpleNamespace(
                status_code=HTTPStatus.OK,
                parsed=SimpleNamespace(
                    access_token="rotated-access-token", refresh_token=None
                ),
            )

        monkeypatch.setattr(
            "geolens.api.auth.refresh_auth_refresh_post.sync_detailed",
            refresh_endpoint,
        )

        calls = {"status": 0}

        def status_endpoint(**kwargs):
            calls["status"] += 1
            if calls["status"] == 1:
                return SimpleNamespace(status_code=HTTPStatus.UNAUTHORIZED, parsed=None)
            return SimpleNamespace(
                status_code=HTTPStatus.OK, parsed=TestDatasetStatus._dataset()
            )

        monkeypatch.setattr(
            "geolens.api.datasets."
            "get_single_dataset_datasets_dataset_id_get.sync_detailed",
            status_endpoint,
        )

        result = runner.invoke(app, ["status", str(DATASET_ID)])

        should_succeed = REFRESH_MATRIX[(provenance, refresh_state)]
        if should_succeed:
            assert result.exit_code == 0, result.output
            assert refresh_calls["count"] == 1, (provenance, refresh_state)
        else:
            assert result.exit_code == EXIT_AUTH, result.output
            assert refresh_calls["count"] == 0, (
                provenance,
                refresh_state,
                "the refresh endpoint must never be called on this row",
            )


# Every one of the four credential-set members
# {bearer, api_key, refresh, refresh_fingerprint} unreadable, one row
# each. bearer/refresh/refresh_fingerprint are all read by the pairing
# check itself: an unreadable one there proves nothing, so the
# expected outcome is uniformly "no deletion, no refresh call, the
# normal auth error." api_key is NOT read by the pairing check at all
# (it is unrelated to which bearer a refresh token rotates) -- its own
# unreadability is tolerated by the ALREADY-tolerant "no marker"
# precedence path, so the honest, code-accurate
# expectation for that row is that the refresh proceeds and succeeds,
# completely unaffected. Included anyway, with its own true
# expectation, to prove unrelated interference does not leak into the
# refresh decision either way.
UNREADABLE_MEMBER_ACCOUNTS = {
    "bearer": INSTANCE,
    "api_key": f"{INSTANCE}:api_key",
    "refresh": f"{INSTANCE}:refresh",
    "refresh_fingerprint": f"{INSTANCE}:refresh_fp",
}
UNREADABLE_MEMBER_BLOCKS_REFRESH = {
    "bearer": True,
    "api_key": False,
    "refresh": True,
    "refresh_fingerprint": True,
}


class TestUnreadableMemberNeverDeletesOrRefreshes:
    """A transient/account-specific KeyringError
    on ANY credential-set member the pairing check actually reads
    (bearer, refresh, refresh_fingerprint) must never be treated as
    "confirmed absent" -- that collapse is exactly what let the
    pairing check judge a possibly-valid refresh token stale and run
    the destructive discard on it (the earlier finding at
    auth.py:1372). api_key is pinned too, with its own true (different)
    expectation, since the pairing check never reads it at all."""

    @pytest.mark.parametrize("member", sorted(UNREADABLE_MEMBER_ACCOUNTS))
    def test_member_unreadable_row(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch, member: str
    ) -> None:
        from geolens_cli import auth as _auth
        from geolens_cli import config as _config
        from geolens_cli._sdk_helpers import EXIT_AUTH
        from geolens_cli.main import app
        from keyring.errors import KeyringError

        monkeypatch.delenv("GEOLENS_TOKEN", raising=False)

        # A fully healthy, PAIRED session -- if the unreadable member
        # were simply ignored (wrongly treated as absent) where it
        # matters, this would otherwise refresh successfully. Proves
        # the outcome is caused by the unreadability itself, not by an
        # already-broken setup.
        bearer = "interactive-bearer-token"
        mock_keyring[("geolens", INSTANCE)] = bearer
        mock_keyring[("geolens", f"{INSTANCE}:refresh")] = "some-refresh-token"
        mock_keyring[("geolens", f"{INSTANCE}:refresh_fp")] = _auth._fingerprint_bearer(
            bearer
        )
        _config.write_default_instance(INSTANCE, username="alice")

        target_account = UNREADABLE_MEMBER_ACCOUNTS[member]
        real_get_password = __import__("keyring").get_password
        real_delete_password = __import__("keyring").delete_password

        def flaky_get_password(service, account):
            if account == target_account:
                raise KeyringError(f"{member} account unreadable")
            return real_get_password(service, account)

        delete_calls: list[str] = []

        def spying_delete_password(service, account):
            delete_calls.append(account)
            return real_delete_password(service, account)

        monkeypatch.setattr("keyring.get_password", flaky_get_password)
        monkeypatch.setattr("keyring.delete_password", spying_delete_password)

        refresh_calls = {"count": 0}

        def refresh_endpoint(**kwargs):
            refresh_calls["count"] += 1
            return SimpleNamespace(
                status_code=HTTPStatus.OK,
                parsed=SimpleNamespace(
                    access_token="rotated-access-token", refresh_token=None
                ),
            )

        monkeypatch.setattr(
            "geolens.api.auth.refresh_auth_refresh_post.sync_detailed",
            refresh_endpoint,
        )

        calls = {"status": 0}

        def status_endpoint(**kwargs):
            calls["status"] += 1
            if calls["status"] == 1:
                return SimpleNamespace(status_code=HTTPStatus.UNAUTHORIZED, parsed=None)
            return SimpleNamespace(
                status_code=HTTPStatus.OK, parsed=TestDatasetStatus._dataset()
            )

        monkeypatch.setattr(
            "geolens.api.datasets."
            "get_single_dataset_datasets_dataset_id_get.sync_detailed",
            status_endpoint,
        )

        result = runner.invoke(app, ["status", str(DATASET_ID)])

        assert delete_calls == [], (
            member,
            "nothing may be deleted when a member's state cannot be confirmed",
        )
        if UNREADABLE_MEMBER_BLOCKS_REFRESH[member]:
            assert result.exit_code == EXIT_AUTH, result.output
            assert refresh_calls["count"] == 0, (
                member,
                "the refresh endpoint must never be called when a "
                "pairing-relevant member is unreadable",
            )
        else:
            # api_key: unrelated to pairing: the tolerant "no marker"
            # precedence path already swallows this read failure,
            # so the refresh proceeds normally.
            assert result.exit_code == 0, result.output
            assert refresh_calls["count"] == 1, member


class TestCodedFailureReasonsRenderAsSentences:
    def test_every_code_the_door_can_emit_is_mapped(self) -> None:
        from geolens_cli.refresh import (
            FAILURE_REASON_MESSAGES,
            INTERNAL_FAILURE_REASON,
            describe_failure_reason,
        )

        assert INTERNAL_FAILURE_REASON in FAILURE_REASON_MESSAGES
        for code, sentence in FAILURE_REASON_MESSAGES.items():
            assert describe_failure_reason(code) == sentence
            assert sentence != code

    def test_a_composed_reason_is_left_alone(self) -> None:
        from geolens_cli.refresh import describe_failure_reason

        composed = "Layer 'parcels' has no geometry column"
        assert describe_failure_reason(composed) == composed

    def test_the_refresh_view_prints_the_sentence_and_not_the_code(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        from geolens_cli.main import app
        from geolens_cli.refresh import (
            FAILURE_REASON_MESSAGES,
            INTERNAL_FAILURE_REASON,
        )

        _seed_login(mock_keyring)
        _patch_refresh_endpoint(monkeypatch, _accepted())
        _patch_run(monkeypatch, status="failed", error_message=INTERNAL_FAILURE_REASON)

        result = runner.invoke(app, ["refresh", str(DATASET_ID), "--wait"])

        assert result.exit_code == 1
        assert INTERNAL_FAILURE_REASON not in result.output
        assert FAILURE_REASON_MESSAGES[INTERNAL_FAILURE_REASON].split(".")[0] in (
            " ".join(result.output.split())
        )

    def test_the_json_payload_carries_the_same_sentence(
        self, runner, tmp_xdg_home, mock_keyring, monkeypatch
    ) -> None:
        from geolens_cli.main import app
        from geolens_cli.refresh import (
            FAILURE_REASON_MESSAGES,
            INTERNAL_FAILURE_REASON,
        )

        _seed_login(mock_keyring)
        _patch_refresh_endpoint(monkeypatch, _accepted())
        _patch_run(monkeypatch, status="failed", error_message=INTERNAL_FAILURE_REASON)

        result = runner.invoke(app, ["--json", "refresh", str(DATASET_ID), "--wait"])

        assert result.exit_code == 1
        assert json.loads(result.output)["error_message"] == (
            FAILURE_REASON_MESSAGES[INTERNAL_FAILURE_REASON]
        )


@pytest.mark.parametrize("wait_flag", ["--wait", "--no-wait"])
@pytest.mark.parametrize("json_mode", [False, True])
def test_initial_unreadable_refresh_202_keeps_dataset_id(
    runner,
    tmp_xdg_home,
    mock_keyring,
    monkeypatch,
    json_mode,
    wait_flag,
):
    import httpx

    from geolens.api.datasets_refresh import (
        refresh_dataset_datasets_dataset_id_refresh_post as refresh_endpoint,
    )
    from geolens_cli._sdk_helpers import EXIT_SERVER
    from geolens_cli.main import app

    real_sync_detailed = refresh_endpoint.sync_detailed

    class _Client:
        def get_httpx_client(self):
            return httpx.Client(
                base_url="https://x.example.com",
                transport=httpx.MockTransport(
                    lambda request: httpx.Response(
                        202, content=b"<!DOCTYPE html><html>unreadable</html>"
                    )
                ),
            )

    def start(**kwargs):
        kwargs["client"] = _Client()
        return real_sync_detailed(**kwargs)

    _seed_login(mock_keyring)
    monkeypatch.setattr(refresh_endpoint, "sync_detailed", start)

    args = (["--json"] if json_mode else []) + [
        "refresh",
        str(DATASET_ID),
        wait_flag,
    ]
    result = runner.invoke(app, args)

    assert result.exit_code == EXIT_SERVER, result.output
    assert "Traceback" not in result.output
    assert "<html>" not in result.output
    if json_mode:
        payload = json.loads(result.stdout)
        assert payload["dataset_id"] == str(DATASET_ID)
        assert payload["job_id"] is None
        assert payload["run_id"] is None
        assert payload["status"] == "unreadable"
        assert payload["stopped_because"] == "unreadable_reply"
        assert "before retrying" in payload["error_message"]
    else:
        assert str(DATASET_ID) in result.output
        assert "started before retrying" in result.output


@pytest.mark.parametrize("status_code", [502, 503, 504])
@pytest.mark.parametrize("json_mode", [False, True])
def test_initial_unreadable_refresh_5xx_reports_unknown_outcome(
    runner,
    tmp_xdg_home,
    mock_keyring,
    monkeypatch,
    json_mode,
    status_code,
):
    import httpx

    from geolens.api.datasets_refresh import (
        refresh_dataset_datasets_dataset_id_refresh_post as refresh_endpoint,
    )
    from geolens_cli._sdk_helpers import EXIT_SERVER
    from geolens_cli.main import app

    real_sync_detailed = refresh_endpoint.sync_detailed

    class _Client:
        raise_on_unexpected_status = False

        def get_httpx_client(self):
            return httpx.Client(
                base_url="https://x.example.com",
                transport=httpx.MockTransport(
                    lambda request: httpx.Response(
                        status_code,
                        content=b"<!DOCTYPE html><html>SECRET_BODY</html>",
                    )
                ),
            )

    def start(**kwargs):
        kwargs["client"] = _Client()
        return real_sync_detailed(**kwargs)

    _seed_login(mock_keyring)
    monkeypatch.setattr(refresh_endpoint, "sync_detailed", start)

    args = (["--json"] if json_mode else []) + ["refresh", str(DATASET_ID)]
    result = runner.invoke(app, args)

    assert result.exit_code == EXIT_SERVER, result.output
    assert str(DATASET_ID) in result.output
    assert "outcome is unknown" in result.output
    assert "before retrying" in result.output
    assert "SECRET_BODY" not in result.output
    assert "<html>" not in result.output
    assert "Traceback" not in result.output
    if json_mode:
        payload = json.loads(result.stdout)
        assert payload["dataset_id"] == str(DATASET_ID)
        assert payload["status"] == "unreadable"
        assert payload["stopped_because"] == "unreadable_reply"
        assert "outcome is unknown" in payload["error_message"]
        assert "SECRET_BODY" not in payload["error_message"]
