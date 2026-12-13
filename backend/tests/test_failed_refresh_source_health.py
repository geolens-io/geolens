"""A failed refresh records what it learned about the source.

A web service is asked again after a failed fetch, with the manual check's own
probe. An outside database's errors already say what failed. STAC refreshes are
covered in test_stac_refresh_1266.
"""

import uuid
from unittest.mock import AsyncMock

import httpx
import pytest
from httpx import MockTransport

from app.modules.catalog.datasets.domain.models import Dataset
from app.platform.database_sources import (
    DatabaseConnectError,
    DatabaseReadTimeoutError,
    DatabaseTableError,
    TableGeometry,
    UnknownDatabaseConnectionError,
)
from app.platform.dataset_origin import (
    KEEP,
    SourceBinding,
    bound_pointer,
    restamp,
)
from app.platform.jobs.models import IngestJob
from app.platform.security import SSRFError
from app.processing.ingest import tasks_database
from app.processing.ingest.ogr import IngestionError
from app.processing.ingest.tasks_reupload import reupload_service

from tests.factories import create_dataset, get_user_id

pytestmark = pytest.mark.anyio

_TABLE = TableGeometry(column="shape", srid=2263, mixed=False)


class _PublishFailed(Exception):
    """What a test raises once the table has been copied."""


@pytest.fixture
def source(monkeypatch):
    """Make the source answer ``respond(request)``, and record what it was asked."""
    asked: list[httpx.Request] = []

    def answers(respond) -> list[httpx.Request]:
        async def handle(request: httpx.Request) -> httpx.Response:
            asked.append(request)
            return respond(request)

        monkeypatch.setattr(
            "app.platform.origin_probe.make_safe_client",
            lambda timeout=10.0, **_: httpx.AsyncClient(
                transport=MockTransport(handle), timeout=timeout
            ),
        )
        return asked

    return answers


def _status(code: int, body: dict | None = None):
    return lambda _request: httpx.Response(code, json=body)


def _raises(exc: Exception):
    def respond(_request):
        raise exc

    return respond


async def _service_refresh(
    session,
    monkeypatch,
    *,
    kind: str = "wfs",
    token: str | None = None,
    spawns=True,
    fetched=False,
    stored=("healthy", None),
) -> Dataset:
    """Refresh a service dataset and reload it. The fetch fails, or with
    ``fetched`` the publish that follows it does."""
    admin_id = await get_user_id(session, "admin")
    arcgis = kind == "arcgis_featureserver"
    service = f"https://svc.test/{uuid.uuid4().hex}"
    url, layer = (f"{service}/FeatureServer", "0") if arcgis else (service, "roads")
    dataset = await create_dataset(session, created_by=admin_id, source_format=kind)
    restamp(
        dataset,
        SourceBinding.service(
            kind, url=url, layer_id=layer, enriched_uri=f"{url}/{layer}"
        ),
        contacted_at=None,
        refreshed_at=KEEP,
        health=stored,
    )
    job = IngestJob(
        dataset_id=dataset.id,
        source_filename=layer,
        source_url=url,
        source_layer=layer,
        created_by=admin_id,
        status="pending",
        attempt_id=uuid.uuid4(),
        user_metadata={
            "reupload": True,
            "refresh": True,
            "dataset_id": str(dataset.id),
            "service_type": "ArcGIS FeatureServer" if arcgis else "WFS 2.0",
            **({"layer_id": 0} if arcgis else {}),
        },
    )
    session.add(job)
    await session.commit()

    async def fetch_fails(*_args, on_spawn=None, **_kwargs):
        if spawns and on_spawn is not None:
            on_spawn()
        if not fetched:
            raise RuntimeError("the fetch failed")

    monkeypatch.setattr(
        "app.platform.security.validate_url_for_ssrf", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        "app.processing.ingest.tasks_vector._fetch_arcgis_layer_meta_or_none",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "app.processing.ingest.tasks_vector._fetch_arcgis_import_page_info",
        AsyncMock(return_value=(None, None, False, None)),
    )
    monkeypatch.setattr(
        "app.processing.ingest.tasks_vector._refuse_truncated_arcgis_fetch",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr("app.processing.ingest.ogr.run_ogr2ogr_service", fetch_fails)
    monkeypatch.setattr(
        "app.processing.ingest.tasks_reupload._ServiceReupload.stage",
        AsyncMock(side_effect=RuntimeError("the publish failed")),
    )
    expected = "the publish failed" if fetched else "the fetch failed"
    with pytest.raises(RuntimeError, match=expected):
        await reupload_service.__wrapped__(  # type: ignore[attr-defined]
            job_id=str(job.id),
            dataset_id=str(dataset.id),
            source_url=url,
            source_layer=layer,
            user_id=str(admin_id),
            attempt_id=str(job.attempt_id),
            token=token,
        )
    await session.refresh(dataset)
    return dataset


@pytest.mark.parametrize(
    ("respond", "health", "detail"),
    [
        (_raises(httpx.ReadTimeout("slow")), "inaccessible", "timeout"),
        (_raises(httpx.ConnectError("down")), "inaccessible", "network_error"),
        (_status(503), "inaccessible", "server_error"),
        (_status(401), "inaccessible", "unauthorized"),
        (_status(404), "missing", "not_found"),
    ],
    ids=["timeout", "connection", "503", "401", "404"],
)
async def test_a_service_that_stopped_answering_is_not_left_healthy(
    test_db_session, monkeypatch, source, respond, health, detail
) -> None:
    source(respond)
    dataset = await _service_refresh(test_db_session, monkeypatch)
    assert (dataset.source_health, dataset.source_health_detail) == (health, detail)
    assert dataset.last_checked_at is not None


async def test_a_removed_arcgis_service_is_not_left_healthy(
    test_db_session, monkeypatch, source
) -> None:
    """ArcGIS answers HTTP 200 with the 404 inside."""
    source(_status(200, {"error": {"code": 404, "message": "Service not found"}}))
    dataset = await _service_refresh(
        test_db_session, monkeypatch, kind="arcgis_featureserver"
    )
    assert (dataset.source_health, dataset.source_health_detail) == (
        "inaccessible",
        "unexpected_status",
    )


async def test_a_failure_of_geolens_own_leaves_an_answering_service_healthy(
    test_db_session, monkeypatch, source
) -> None:
    source(_status(200))
    dataset = await _service_refresh(test_db_session, monkeypatch)
    assert (dataset.source_health, dataset.source_health_detail) == ("healthy", None)


async def test_a_publish_that_fails_after_a_good_fetch_still_clears_the_verdict(
    test_db_session, monkeypatch, source
) -> None:
    asked = source(_status(503))
    dataset = await _service_refresh(
        test_db_session,
        monkeypatch,
        fetched=True,
        stored=("inaccessible", "timeout"),
    )
    assert asked == []
    assert (dataset.source_health, dataset.source_health_detail) == ("healthy", None)


async def test_a_check_that_breaks_never_hides_why_the_fetch_failed(
    test_db_session, monkeypatch
) -> None:
    monkeypatch.setattr(
        "app.processing.ingest.tasks_reupload.probe_service_origin",
        AsyncMock(side_effect=RuntimeError("the check broke")),
    )
    dataset = await _service_refresh(test_db_session, monkeypatch)
    assert dataset.source_health == "healthy"
    assert dataset.last_checked_at is not None


async def test_a_source_the_policy_refuses_keeps_its_verdict(
    test_db_session, monkeypatch, source
) -> None:
    source(_raises(SSRFError("private address")))
    dataset = await _service_refresh(test_db_session, monkeypatch)
    assert (dataset.source_health, dataset.source_health_detail) == ("healthy", None)


async def test_a_refused_probe_is_no_news_when_the_refresh_had_a_credential(
    test_db_session, monkeypatch, source
) -> None:
    """The probe sends no credential, so a protected service refuses it."""
    asked = source(_status(401))
    dataset = await _service_refresh(
        test_db_session, monkeypatch, token="Authorization: Bearer test-value"
    )
    assert asked and "authorization" not in asked[0].headers
    assert (dataset.source_health, dataset.source_health_detail) == ("healthy", None)


async def test_a_fetch_that_never_left_geolens_asks_the_source_nothing(
    test_db_session, monkeypatch, source
) -> None:
    asked = source(_status(503))
    dataset = await _service_refresh(test_db_session, monkeypatch, spawns=False)
    assert asked == []
    assert dataset.source_health == "healthy"
    assert dataset.last_checked_at is None


async def _database_refresh(
    session, monkeypatch, *, probe, copy=None, stored=("healthy", None)
) -> Dataset:
    """Refresh a database dataset whose reads end in ``probe`` and ``copy``."""
    admin_id = await get_user_id(session, "admin")
    dataset = await create_dataset(
        session, created_by=admin_id, source_format="database"
    )
    restamp(
        dataset,
        SourceBinding.database("gis", schema="dbo", table=f"t_{uuid.uuid4().hex}"),
        contacted_at=None,
        refreshed_at=KEEP,
        health=stored,
    )
    job = IngestJob(
        dataset_id=dataset.id,
        source_filename="dbo.parcels",
        created_by=admin_id,
        status="pending",
        attempt_id=uuid.uuid4(),
        user_metadata={"refresh": True, "dataset_id": str(dataset.id)},
    )
    session.add(job)
    await session.commit()
    monkeypatch.setattr(tasks_database, "probe_table_geometry", probe)
    if copy is not None:
        monkeypatch.setattr(tasks_database, "copy_database_table", copy)
    try:
        await tasks_database.refresh_database.func.__wrapped__(
            job_id=str(job.id),
            dataset_id=str(dataset.id),
            user_id=str(admin_id),
            attempt_id=str(job.attempt_id),
        )
    except (IngestionError, _PublishFailed):
        pass
    await session.refresh(job)
    assert job.status == "failed"
    await session.refresh(dataset)
    return dataset


@pytest.mark.parametrize(
    ("error", "detail"),
    [
        (DatabaseConnectError("gis"), "network_error"),
        (DatabaseReadTimeoutError("gis", 30), "timeout"),
        (DatabaseTableError("gis"), "unexpected_status"),
    ],
    ids=["connect", "timeout", "table"],
)
async def test_a_database_that_cannot_be_read_is_not_left_healthy(
    test_db_session, monkeypatch, error, detail
) -> None:
    dataset = await _database_refresh(
        test_db_session, monkeypatch, probe=AsyncMock(side_effect=error)
    )
    assert (dataset.source_health, dataset.source_health_detail) == (
        "inaccessible",
        detail,
    )
    assert dataset.last_checked_at is not None


@pytest.mark.parametrize(
    ("failure", "asked_again", "expected"),
    [
        (IngestionError("timed out"), _TABLE, ("healthy", None)),
        (
            IngestionError("timed out"),
            DatabaseConnectError("gis"),
            ("inaccessible", "network_error"),
        ),
        (
            tasks_database.DatabaseImportError("copying failed"),
            DatabaseConnectError("gis"),
            ("inaccessible", "network_error"),
        ),
    ],
    ids=["slow copy, source up", "stalled source", "dropped mid-copy"],
)
async def test_a_copy_that_fails_without_naming_the_source_asks_it_again(
    test_db_session, monkeypatch, failure, asked_again, expected
) -> None:
    """The copy also writes GeoLens's own database."""
    dataset = await _database_refresh(
        test_db_session,
        monkeypatch,
        probe=AsyncMock(side_effect=[_TABLE, asked_again]),
        copy=AsyncMock(side_effect=failure),
    )
    assert (dataset.source_health, dataset.source_health_detail) == expected
    assert dataset.last_checked_at is not None


async def test_a_second_read_that_breaks_never_hides_why_the_copy_failed(
    test_db_session, monkeypatch
) -> None:
    dataset = await _database_refresh(
        test_db_session,
        monkeypatch,
        probe=AsyncMock(side_effect=[_TABLE, OSError("no space left")]),
        copy=AsyncMock(side_effect=IngestionError("timed out")),
    )
    assert dataset.source_health == "healthy"


async def test_a_table_that_was_copied_clears_the_verdict_before_it_publishes(
    test_db_session, monkeypatch
) -> None:
    monkeypatch.setattr(tasks_database, "_live_geometry_types", AsyncMock())
    monkeypatch.setattr(tasks_database, "_table_row_count", AsyncMock(return_value=-1))
    monkeypatch.setattr(
        tasks_database._DatabaseRefresh, "stage", AsyncMock(side_effect=_PublishFailed)
    )
    dataset = await _database_refresh(
        test_db_session,
        monkeypatch,
        probe=AsyncMock(return_value=_TABLE),
        copy=AsyncMock(return_value=0),
        stored=("inaccessible", "timeout"),
    )
    assert (dataset.source_health, dataset.source_health_detail) == ("healthy", None)


async def test_a_connection_the_operator_removed_says_nothing_about_the_source(
    test_db_session, monkeypatch
) -> None:
    dataset = await _database_refresh(
        test_db_session,
        monkeypatch,
        probe=AsyncMock(side_effect=UnknownDatabaseConnectionError("gis")),
    )
    assert dataset.source_health == "healthy"
    assert dataset.last_checked_at is None


async def test_a_table_geolens_refuses_was_still_read(
    test_db_session, monkeypatch
) -> None:
    dataset = await _database_refresh(
        test_db_session,
        monkeypatch,
        probe=AsyncMock(return_value=TableGeometry(column="g", srid=None, mixed=True)),
    )
    assert (dataset.source_health, dataset.source_health_detail) == ("healthy", None)
    assert dataset.last_checked_at is not None


async def test_a_table_held_for_review_was_read(test_db_session) -> None:
    admin_id = await get_user_id(test_db_session, "admin")
    dataset = await create_dataset(
        test_db_session, created_by=admin_id, source_format="database"
    )
    restamp(
        dataset,
        SourceBinding.database("gis", schema="dbo", table=f"t_{uuid.uuid4().hex}"),
        contacted_at=None,
        refreshed_at=KEEP,
        health=("inaccessible", "timeout"),
    )
    await test_db_session.commit()
    strategy = tasks_database._DatabaseRefresh(
        job_id=str(uuid.uuid4()), user_id=str(admin_id)
    )
    strategy.bound = bound_pointer(dataset)

    await strategy._hold_back(test_db_session, dataset=dataset)

    await test_db_session.refresh(dataset)
    assert (dataset.source_health, dataset.source_health_detail) == ("healthy", None)
    assert dataset.last_checked_at is not None
