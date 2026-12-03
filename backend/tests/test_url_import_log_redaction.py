"""A URL import logs its URL as scheme, host and path only, never the query or userinfo."""

import uuid

import pytest
import structlog
from httpx import AsyncClient

from app.core.url_redaction import UNPARSABLE_URL, credential_free_url
from app.platform.jobs.models import IngestJob
from app.platform.security import SSRFError

_TICKET_URL = "https://files.example.test/roads.geojson?download_ticket=tkt-5ecret"
_USERINFO_URL = "https://u:hunter2@files.example.test/roads.geojson"
# urlsplit raises "Invalid IPv6 URL" on the unclosed bracket.
_MALFORMED_URL = "https://u:hunter2@[::1/roads.geojson?download_ticket=tkt-5ecret"
_SECRETS = ("tkt-5ecret", "hunter2")


def _install_validator(monkeypatch, exc: BaseException | None) -> None:
    async def _validate(url):
        if exc is not None:
            raise exc

    monkeypatch.setattr("app.platform.security.validate_url_for_ssrf", _validate)


def _stub_defer(monkeypatch) -> None:
    async def _fake_defer(task, /, **kwargs):
        return None

    monkeypatch.setattr(
        "app.core.db.tenant_session.defer_async_with_tenant", _fake_defer
    )


def _events(logs: list[dict], name: str) -> list[dict]:
    return [log for log in logs if log["event"] == name]


def _assert_no_secret(logs: list[dict]) -> None:
    for secret in _SECRETS:
        assert secret not in repr(logs)


@pytest.mark.parametrize("url", [_TICKET_URL, _USERINFO_URL])
async def test_the_queued_event_logs_only_scheme_host_and_path(
    client: AsyncClient, admin_auth_header: dict, monkeypatch, url
):
    _install_validator(monkeypatch, None)
    _stub_defer(monkeypatch)
    with structlog.testing.capture_logs() as logs:
        resp = await client.post(
            "/ingest/upload/url", json={"url": url}, headers=admin_auth_header
        )
    assert resp.status_code == 201, resp.text

    [queued] = _events(logs, "url_import_queued")
    assert queued["url"] == "https://files.example.test/roads.geojson"
    _assert_no_secret(logs)


@pytest.mark.parametrize(
    ("url", "logged"),
    [
        (_TICKET_URL, "https://files.example.test/roads.geojson"),
        (_USERINFO_URL, "https://files.example.test/roads.geojson"),
        (_MALFORMED_URL, "<unparsable URL>"),
    ],
)
async def test_a_refused_url_is_logged_without_its_credential(
    client: AsyncClient, admin_auth_header: dict, monkeypatch, url, logged
):
    _install_validator(
        monkeypatch,
        SSRFError("URLs targeting private/internal networks are not allowed"),
    )
    with structlog.testing.capture_logs() as logs:
        resp = await client.post(
            "/ingest/upload/url",
            json={"url": url, "filename": "roads.geojson"},
            headers=admin_auth_header,
        )
    assert resp.status_code == 400, resp.text

    [blocked] = _events(logs, "url_import_ssrf_blocked")
    assert blocked["url"] == logged
    _assert_no_secret(logs)


@pytest.mark.parametrize(
    ("url", "logged"),
    [
        (_TICKET_URL, "https://files.example.test/roads.geojson"),
        (_MALFORMED_URL, "<unparsable URL>"),
    ],
)
async def test_an_unexpected_failure_logs_the_url_without_its_credential(
    client: AsyncClient, admin_auth_header: dict, monkeypatch, url, logged
):
    _install_validator(monkeypatch, RuntimeError("resolver crashed"))
    with structlog.testing.capture_logs() as logs:
        resp = await client.post(
            "/ingest/upload/url",
            json={"url": url, "filename": "roads.geojson"},
            headers=admin_auth_header,
        )
    assert resp.status_code == 500, resp.text

    [failed] = _events(logs, "Unexpected error during URL import")
    assert failed["url"] == logged
    _assert_no_secret(logs)


async def test_an_accepted_url_the_log_withholds_is_still_stored(
    client: AsyncClient, admin_auth_header: dict, test_db_session, monkeypatch
):
    url = (
        "https://files.example.test:8443/@team/roads.geojson?download_ticket=tkt-5ecret"
    )
    _install_validator(monkeypatch, None)
    _stub_defer(monkeypatch)
    with structlog.testing.capture_logs() as logs:
        resp = await client.post(
            "/ingest/upload/url", json={"url": url}, headers=admin_auth_header
        )
    assert resp.status_code == 201, resp.text

    [queued] = _events(logs, "url_import_queued")
    assert queued["url"] == UNPARSABLE_URL
    job = await test_db_session.get(IngestJob, uuid.UUID(resp.json()["job_id"]))
    assert job.user_metadata["url_import"] == (
        "https://files.example.test:8443/@team/roads.geojson"
    )


@pytest.mark.parametrize(
    ("url", "logged"),
    [
        (_TICKET_URL, "https://files.example.test/roads.geojson"),
        (_USERINFO_URL, "https://files.example.test/roads.geojson"),
        (
            "https://files.example.test:8080/a/b.geojson#x",
            "https://files.example.test:8080/a/b.geojson",
        ),
        (
            "WFS:https://gis.example.test/wfs?ticket=t",
            "WFS:https://gis.example.test/wfs",
        ),
        (_MALFORMED_URL, UNPARSABLE_URL),
        ("https:u:hunter2@files.example.test/roads.geojson", UNPARSABLE_URL),
        ("https://\\/u:hunter2@files.example.test/roads.geojson", UNPARSABLE_URL),
        ("https://u:hun?ter2@files.example.test/roads.geojson", UNPARSABLE_URL),
        ("https://u:12?hunter2@files.example.test/roads.geojson", UNPARSABLE_URL),
        ("https://u:12#hunter2@files.example.test/roads.geojson", UNPARSABLE_URL),
        ("https://u:hun/ter2@files.example.test/roads.geojson", UNPARSABLE_URL),
        ("https://files.example.test:99999999/roads.geojson", UNPARSABLE_URL),
        (
            "https://127.0.0.1:12/alpha/beta@files.example.test/r.geojson",
            UNPARSABLE_URL,
        ),
        (
            "//files.example.test/r.geojson?download_ticket=t&s=WFS:https://h.test",
            "//files.example.test/r.geojson",
        ),
        (
            "WFS:HTTPS://gis.example.test/wfs?ticket=t",
            "WFS:https://gis.example.test/wfs",
        ),
    ],
)
def test_the_logged_form_of_a_url(url, logged):
    assert credential_free_url(url) == logged
