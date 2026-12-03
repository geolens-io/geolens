"""A Procrastinate record logs a task's URL argument without its query, fragment or userinfo."""

import json
import logging

import pytest
from procrastinate.jobs import Job

from tests._logging_state import configured_logging

_URL = (
    "https://u:hunter2@files.example.test/roads.geojson?download_ticket=tkt-5ecret#frag"
)
_SECRETS = ("tkt-5ecret", "hunter2", "frag")


class _ListHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))


def _emit(logger_name: str, message: str, extra: dict) -> str:
    """The JSON line the configured pipeline renders for one stdlib record."""
    with configured_logging(json_logs=True, log_level="DEBUG"):
        root = logging.getLogger()
        capture = _ListHandler()
        capture.setFormatter(root.handlers[0].formatter)
        root.addHandler(capture)
        try:
            logging.getLogger(logger_name).info(message, extra=extra)
        finally:
            root.removeHandler(capture)
    [line] = capture.lines
    return line


def _job(task_kwargs: dict) -> Job:
    return Job(
        id=42,
        queue="ingest",
        lock=None,
        queueing_lock=None,
        task_name="fetch_url",
        task_kwargs=task_kwargs,
    )


def _records(job: Job) -> list:
    return [
        pytest.param(
            "procrastinate.jobs",
            "Deferred 1 job",
            {"action": "jobs_deferred", "jobs": [job.log_context()]},
            id="deferred",
        ),
        pytest.param(
            "procrastinate.worker",
            f"Starting job {job.call_string}",
            {"action": "start_job", "job": job.log_context()},
            id="starting",
        ),
    ]


def _logged_job(line: str) -> dict:
    data = json.loads(line)
    return data["jobs"][0] if "jobs" in data else data["job"]


@pytest.mark.parametrize(
    ("url", "cut"),
    [
        (_URL, "https://files.example.test/roads.geojson"),
        (
            "https://files.example.test/O'Brien.geojson?download_ticket=tkt-5ecret",
            "https://files.example.test/O'Brien.geojson",
        ),
        (
            "HTTPS://files.example.test/roads.geojson?download_ticket=tkt-5ecret",
            "https://files.example.test/roads.geojson",
        ),
    ],
    ids=["userinfo-fragment", "quote-in-path", "uppercase-scheme"],
)
@pytest.mark.parametrize("record", [0, 1], ids=["deferred", "starting"])
def test_a_job_url_argument_is_logged_without_its_query(url, cut, record):
    job = _job({"job_id": "j-1", "url": url, "filename": "roads.geojson"})
    logger_name, message, extra = _records(job)[record].values
    assert url in repr(extra)  # the record carries the full URL before the scrub

    line = _emit(logger_name, message, extra)

    for secret in _SECRETS:
        assert secret not in line
    logged = _logged_job(line)
    assert logged["task_kwargs"]["url"] == cut
    assert f"url={cut!r}" in logged["call_string"]
    assert "filename='roads.geojson'" in logged["call_string"]
    if record:
        assert json.loads(line)["event"] == f"Starting job {logged['call_string']}"


def test_a_url_keyed_map_in_a_job_argument_is_logged_without_its_query():
    sources = {
        "https://files.example.test/roads?download_ticket=tkt-5ecret": "a",
        "https://files.example.test/roads?download_ticket=other-5ecret": "b",
    }
    job = _job({"mask": {"sources": sources}})
    [deferred, _] = _records(job)

    line = _emit(*deferred.values)

    assert "5ecret" not in line
    logged = _logged_job(line)["task_kwargs"]["mask"]["sources"]
    assert sorted(logged.values()) == ["a", "b"]
    assert all(key.startswith("https://files.example.test/roads") for key in logged)


def test_a_url_in_another_logger_keeps_its_ordinary_query():
    plain = "https://host.example.test/path?f=json&where=1%3D1"

    data = json.loads(_emit("app.example", "fetched", {"detail": plain}))

    assert data["detail"] == plain
